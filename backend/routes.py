"""HTTP routes (Flask blueprint): static serving, status, asset listing,
thumbnail/playback/download proxies, queue management and the SSE stream.
"""
import json
import math
import os
import queue
import shutil
import threading
from collections import OrderedDict
import sqlite3
import time
from datetime import date, datetime, time as datetime_time, timedelta, timezone
from functools import partial
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import requests
from flask import (
    Blueprint, Response, jsonify, request, send_file, send_from_directory,
    stream_with_context,
)

from backend.config import (
    BACKUP_DIR, FRONTEND_PER_PAGE, HTTP_TIMEOUT,
    MAX_PER_PAGE, STATIC_DIR,
    average_bitrate, get_env, human_duration, human_size, parse_duration, utcnow_iso,
)
from backend.state import (
    _asset_key_lock,
    _asset_key_map,
    _jobs,
    _queue_order,
    _state_lock,
    _sub_lock,
    _subscribers,
    _job_updates,
    _server_session,
    _tagging,
    kill_proc,
)
from backend.db import db_delete_jobs
from backend import scheduler, statuses
from backend.immich_api import (
    UUID_RE, asset_codec, clean_tag_name, collect_motion_photos, detect_immich_version,
    env_for_asset_verified, env_for_key, fetch_asset, fetch_key_owners,
    fetch_users, immich_headers, motion_summary, norm_media, owner_name_for,
    paginate_summaries, search_metadata_all, video_summary,
    search_metadata_filtered, StructuredSearchError, supports_structured_search,
    _key_env_for_asset,
)
from backend.browse import build_filter, collect_filtered, discover, metadata_filters
from backend.jxl_probe import lossless_jxl_only
from backend.jobs import (
    broadcast,
    broadcast_queue_update,
    cleanup_encoded_file,
    cleanup_temp,
    compute_stats,
    do_recompress_motion,
    do_replace,
    do_strip_motion,
    emit_job_update,
    new_job,
    persist_if_terminal,
    public_job,
    update_job,
    schedule_job,
    schedule_confirmation,
)
from backend.media import available_encoders, cpu_count, image_preview_path

bp = Blueprint("main", __name__)

# Completed scans, kept until the user rescans or the server restarts. Only the
# most recently used few are kept, since each holds a whole library listing.
_asset_cache = OrderedDict()
_asset_cache_lock = threading.Lock()
ASSET_CACHE_SCANS = 8


def _cached_asset_summaries(key):
    """Return (scanned_at, copy of the summaries) for a completed scan, if one exists."""
    with _asset_cache_lock:
        cached = _asset_cache.get(key)
        if not cached:
            return None
        _asset_cache.move_to_end(key)
        return cached[0], list(cached[1])


def _cache_asset_summaries(key, summaries):
    scanned_at = utcnow_iso()
    with _asset_cache_lock:
        _asset_cache[key] = (scanned_at, list(summaries))
        _asset_cache.move_to_end(key)
        while len(_asset_cache) > ASSET_CACHE_SCANS:
            _asset_cache.popitem(last=False)
    return scanned_at


def _optional_number(args, name):
    """A blank parameter is unbounded; anything else must be a number of zero or more."""
    raw = (args.get(name) or "").strip()
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        value = -1.0
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"{name} must be a number of zero or more.")
    return value


def _narrow_summaries(summaries, max_bytes, min_mp, max_mp, formats, lossless_only=None):
    """Apply the filters that need no rescan, and count formats before the format filter.

    `lossless_only` downloads part of each JXL, so it runs after every cheaper filter.
    """
    kept = []
    for summary in summaries:
        if max_bytes is not None and summary["size"] > max_bytes:
            continue
        mp = summary.get("megapixels")
        if (min_mp is not None or max_mp is not None) and mp is None:
            continue
        if (min_mp is not None and mp < min_mp) or (max_mp is not None and mp > max_mp):
            continue
        kept.append(summary)
    unchecked = None
    if lossless_only:
        kept, unchecked = ([], 0) if formats and "JXL" not in formats else lossless_only(kept)
    counts = {}
    for summary in kept:
        if summary.get("format"):
            counts[summary["format"]] = counts.get(summary["format"], 0) + 1
    if formats:
        kept = [summary for summary in kept if summary.get("format") in formats]
    return kept, counts, unchecked


def _normalise_capture_dates(args):
    """Validate date inputs and convert their chosen-zone days to UTC bounds."""
    date_from_raw = (args.get("date_from") or "").strip()
    date_to_raw = (args.get("date_to") or "").strip()
    if not date_from_raw and not date_to_raw:
        return None, None

    timezone_name = (args.get("timezone") or "").strip()
    if not timezone_name:
        return None, "A timezone is required when filtering by capture date."
    try:
        selected_timezone = ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError:
        return None, "The selected timezone is not available on this server."

    def parse_date(value):
        if not value:
            return None
        if len(value) != 10 or value[4] != "-" or value[7] != "-":
            raise ValueError
        return date.fromisoformat(value)

    try:
        date_from = parse_date(date_from_raw)
        date_to = parse_date(date_to_raw)
    except ValueError:
        return None, "Capture dates must use the YYYY-MM-DD format."
    if date_from and date_to and date_from > date_to:
        return None, "The capture-date start must not be after the end date."

    def utc_start(day):
        local = datetime.combine(day, datetime_time.min, tzinfo=selected_timezone)
        return local.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")

    end_exclusive = (
        datetime.combine(date_to + timedelta(days=1), datetime_time.min, tzinfo=selected_timezone)
        .astimezone(timezone.utc)
        if date_to else None
    )

    return {
        "date_from": date_from_raw,
        "date_to": date_to_raw,
        "timezone": timezone_name,
        "start": utc_start(date_from) if date_from else None,
        # Calendar arithmetic retains midnight across daylight-saving changes.
        "end": end_exclusive.isoformat().replace("+00:00", "Z") if end_exclusive else None,
        # Legacy Immich's takenBefore comparison is inclusive, unlike the
        # structured filter's half-open `lt` bound.
        "legacy_end": (
            (end_exclusive - timedelta(microseconds=1)).isoformat().replace("+00:00", "Z")
            if end_exclusive else None
        ),
    }, None


def _legacy_capture_filter(capture_dates):
    """Build the pre-v3.2 date parameters, whose upper bound is inclusive."""
    asset_filter = {}
    if capture_dates["start"]:
        asset_filter["takenAfter"] = capture_dates["start"]
    if capture_dates["legacy_end"]:
        asset_filter["takenBefore"] = capture_dates["legacy_end"]
    return asset_filter


@bp.before_request
def _validate_asset_id():
    """Reject any non-UUID `asset_id` path segment before it reaches the
    filesystem (src/backup paths) or the upstream Immich URL builders. This
    closes path-traversal and request-injection via the `<asset_id>` route var.
    """
    asset_id = (request.view_args or {}).get("asset_id")
    if asset_id is not None and not UUID_RE.fullmatch(str(asset_id)):
        return jsonify({"error": "Invalid asset id"}), 400




@bp.route("/")
def index():
    return send_from_directory(STATIC_DIR, "index.html")


@bp.route("/static/<path:filename>")
def static_files(filename):
    return send_from_directory(STATIC_DIR, filename)


# --------------------------------------------------------------------------- #
# Routes: status
# --------------------------------------------------------------------------- #

@bp.route("/api/status")
def api_status():
    env = get_env()
    handbrake = shutil.which("HandBrakeCLI") is not None
    ffprobe = shutil.which("ffprobe") is not None
    ffmpeg = shutil.which("ffmpeg") is not None
    n_keys = len(env.get("api_keys") or [])
    api_key_set = n_keys > 0
    immich_version = detect_immich_version(env)
    ok = bool(env["url"]) and api_key_set
    msg = "OK" if ok else "Missing configuration (IMMICH_URL / IMMICH_API_KEY)"
    return jsonify({
        "ok": ok,
        "msg": msg,
        "env": {
            "IMMICH_URL": env["url"],
            "api_key_set": api_key_set,
            "api_key_count": n_keys,
        },
        "handbrake": handbrake,
        "ffprobe": ffprobe,
        "ffmpeg": ffmpeg,
        "immich_version": immich_version,
    })


@bp.route("/api/capabilities")
def api_capabilities():
    """Video encoders, JPEG XL tools, and the CPU-core
    preflight max. Static for the process lifetime; the UI fetches it once to
    populate the encoder dropdown and cap the CPU-cores control."""
    return jsonify({
        "encoders": available_encoders(),
        "cpu_count": cpu_count(),
        "jpeg_xl": bool(shutil.which("cjxl") and shutil.which("djxl")),
        "raw": bool(shutil.which("dcraw_emu") or shutil.which("sips")),
    })


# --------------------------------------------------------------------------- #
# Routes: videos
# --------------------------------------------------------------------------- #

def _browse_key_indices(env):
    raw = request.args.get("keys")
    count = len(env.get("api_keys") or [])
    if raw is None:
        return list(range(count))
    parts = raw.split(",")
    if any(not part.strip().isdigit() or not 0 <= int(part) < count for part in parts):
        raise ValueError("Select at least one valid library.")
    return sorted(set(int(part) for part in parts))


@bp.route("/api/browse/<kind>")
def api_browse_metadata(kind):
    if kind not in ("albums", "people"):
        return jsonify({"error": "Unknown browse metadata."}), 404
    env = get_env()
    if not env["url"] or not env.get("api_keys"):
        return jsonify({"error": "Immich not configured"}), 400
    try:
        indices = _browse_key_indices(env)
        items = discover(env, indices, kind, (request.args.get("search") or "").strip())
        return jsonify({"items": items})
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except StructuredSearchError as exc:
        return jsonify({"error": str(exc)}), 502


@bp.route("/api/assets")
def api_assets():
    env = get_env()
    page = max(1, request.args.get("page", 1, type=int))
    media = norm_media(request.args.get("media"))
    immich_type = "IMAGE" if media in ("image", "motionphoto") else "VIDEO"
    sort = request.args.get("sort", "size")
    order = request.args.get("order", "desc")
    codec_filter = (request.args.get("codec") or "").strip().lower()
    user_filter = (request.args.get("user") or "").strip()
    search_filter = (request.args.get("search") or "").strip().lower()
    min_gb_param = request.args.get("min_gb")
    min_mb_param = request.args.get("min_mb")
    try:
        metadata = metadata_filters(request.args)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    has_metadata = any(metadata.values())
    capture_dates, date_error = _normalise_capture_dates(request.args)
    if date_error:
        return jsonify({"error": date_error}), 400

    # Beyond the fixed steps the UI offers one option holding the whole result
    # set, so any positive size is legitimate. The ceiling only keeps a bad
    # request from asking for an unbounded slice.
    per_page = request.args.get("per_page", FRONTEND_PER_PAGE, type=int)
    if not per_page or per_page < 1:
        per_page = FRONTEND_PER_PAGE
    per_page = min(per_page, MAX_PER_PAGE)

    other_codec = media == "video" and codec_filter in ("__other__", "other")

    if sort not in ("size", "date", "name", "duration", "savings", "bitrate"):
        sort = "size"
    if order not in ("asc", "desc"):
        order = "desc"

    if min_mb_param not in (None, ""):
        try:
            min_bytes = int(float(min_mb_param) * 1024 ** 2)
        except (TypeError, ValueError):
            min_bytes = 0
    else:
        try:
            min_gb = float(min_gb_param) if min_gb_param not in (None, "") else 0.0
        except (TypeError, ValueError):
            min_gb = 0.0
        min_bytes = int(min_gb * 1024 ** 3)
    try:
        max_mb = _optional_number(request.args, "max_mb")
        min_mp = _optional_number(request.args, "min_mp")
        max_mp = _optional_number(request.args, "max_mp")
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    max_bytes = None if max_mb is None else int(max_mb * 1024 ** 2)
    if max_bytes is not None and max_bytes < min_bytes:
        return jsonify({"error": "The maximum size must not be lower than the minimum size."}), 400
    if min_mp is not None and max_mp is not None and max_mp < min_mp:
        return jsonify({"error": "The maximum megapixels must not be lower than the minimum."}), 400
    format_filter = {value.strip().upper() for value in request.args.getlist("format") if value.strip()}

    jxl_lossless = media == "image" and request.args.get("jxl_lossless") == "1"

    def respond(summaries, scanned_at):
        if search_filter:
            summaries = [v for v in summaries if search_filter in (v["name"] or "").lower()]
        summaries, formats, unchecked = _narrow_summaries(
            summaries, max_bytes, min_mp, max_mp, format_filter,
            partial(lossless_jxl_only, env) if jxl_lossless else None)
        extra = {} if unchecked is None else {"jxl_unchecked": unchecked}
        return paginate_summaries(summaries, sort, order, page, per_page, formats,
                                  scanned_at=scanned_at, **extra)

    def publish(summaries):
        return respond(summaries, _cache_asset_summaries(cache_key, summaries))

    api_keys = env.get("api_keys") or []
    if not env["url"] or not api_keys:
        return jsonify({"total": 0, "page": page, "per_page": per_page,
                        "assets": [], "error": "Immich not configured"})

    # `keys` restricts the scan to a subset of API keys (by index); empty = all.
    try:
        key_indices = _browse_key_indices(env)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    if has_metadata and not supports_structured_search(env):
        return jsonify({"error": "Album, people, location and tag filters require a verified Immich 3.2+ server. Check /api/status or clear these filters."}), 400

    cache_key = (
        env["url"], tuple(api_keys), tuple(key_indices), media, min_bytes,
        codec_filter, user_filter,
        (capture_dates or {}).get("start"), (capture_dates or {}).get("end"),
        (capture_dates or {}).get("timezone"),
        metadata["album_id"], tuple(metadata["person_ids"]), tuple(metadata["exclude_person_ids"]),
        metadata["city"], metadata["state"], metadata["country"],
        # A replacement tagged since the scan has to disappear from it.
        metadata["exclude_tag"], _tagging.version if metadata["exclude_tag"] else None,
    )
    # Only a rescan the user asks for bypasses the cache; filters, sorting and paging reuse it.
    cached = None if request.args.get("refresh") == "1" else _cached_asset_summaries(cache_key)
    if cached is not None:
        return respond(cached[1], cached[0])

    fetch_users(env)
    if has_metadata:
        try:
            summaries, assignments = collect_filtered(
                env, key_indices, media, metadata, capture_dates,
                min_bytes, user_filter, "", codec_filter)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        except StructuredSearchError as exc:
            return jsonify({"error": str(exc)}), 502
        with _asset_key_lock:
            _asset_key_map.update(assignments)
        return publish(summaries)
    # Immich 3.0 and 3.1 only know the page-based search with flat fields.
    asset_filter = (build_filter(media, metadata, capture_dates)
                    if supports_structured_search(env) else None)

    if media == "motionphoto":
        try:
            summaries = collect_motion_photos(
                env, key_indices, min_bytes, user_filter, "",
                asset_filter,
                _legacy_capture_filter(capture_dates) if capture_dates and asset_filter is None else None)
        except StructuredSearchError as exc:
            return jsonify({"error": str(exc)}), 502
        return publish(summaries)

    legacy_body = {"type": immich_type, "withExif": True}
    if capture_dates:
        legacy_body.update(_legacy_capture_filter(capture_dates))
    # collected is a list of (asset_dict, key_idx) tuples
    collected: list = []
    for key_idx in key_indices:
        key_env = env_for_key(env, key_idx)
        try:
            found = (search_metadata_filtered(key_env, asset_filter) if asset_filter is not None
                     else search_metadata_all(key_env, legacy_body))
        except StructuredSearchError as exc:
            return jsonify({"error": str(exc)}), 502
        collected.extend((asset, key_idx) for asset in found)

    # Populate the asset→key map so per-asset operations use the right key.
    with _asset_key_lock:
        for asset, key_idx in collected:
            aid = asset.get("id")
            if aid:
                _asset_key_map[aid] = key_idx

    known_codecs = ("h264", "hevc", "av1")
    summaries = []
    for asset, key_idx in collected:
        key_env = env_for_key(env, key_idx)
        summary = video_summary(key_env, asset, media=media)
        if summary["size"] < min_bytes:
            continue
        if media == "video":
            codec_value = (summary["codec"] or "").lower()
            if other_codec:
                if codec_value in known_codecs:
                    continue
            elif codec_filter and codec_value != codec_filter:
                continue
        if user_filter and summary["owner_id"] != user_filter:
            continue
        summaries.append(summary)

    return publish(summaries)


def resolve_asset_summary(env, api_keys, asset_id):
    """Fetch a single asset by id (trying each API key) and build a list summary
    with its correct media type — video, image, or motionphoto (a still image
    that carries a hidden motion video). Returns None if not found on any key."""
    for key_idx in range(len(api_keys)):
        key_env = env_for_key(env, key_idx)
        asset = fetch_asset(key_env, asset_id)
        if not asset or not asset.get("id"):
            continue
        with _asset_key_lock:
            _asset_key_map[asset_id] = key_idx
        atype = (asset.get("type") or "").upper()
        if atype == "IMAGE" and asset.get("livePhotoVideoId"):
            vasset = fetch_asset(key_env, asset["livePhotoVideoId"])
            vinfo = (vasset or {}).get("exifInfo") or {}
            try:
                vsize = int(vinfo.get("fileSizeInByte") or (vasset or {}).get("fileSizeInByte") or 0)
            except (TypeError, ValueError):
                vsize = 0
            return motion_summary(key_env, asset, vasset, vsize)
        if atype == "IMAGE":
            return video_summary(key_env, asset, media="image")
        return video_summary(key_env, asset, media="video")
    return None


@bp.route("/api/resolve", methods=["POST"])
def api_resolve():
    """Resolve assets referenced by Immich URL, /photos/<id>, or bare id into list
    summaries, so specific assets can be added without the threshold listing."""
    env = get_env()
    api_keys = env.get("api_keys") or []
    if not env["url"] or not api_keys:
        return jsonify({"assets": [], "errors": [], "error": "Immich not configured"}), 503
    body = request.get_json(silent=True) or {}
    items = body.get("items") or []
    if isinstance(items, str):
        items = [items]
    fetch_users(env)

    assets, errors, seen = [], [], set()
    for raw in items:
        s = str(raw or "").strip()
        if not s:
            continue
        match = UUID_RE.search(s)
        if not match:
            errors.append({"input": s, "reason": "no asset id found"})
            continue
        aid = match.group(0).lower()
        if aid in seen:
            continue
        seen.add(aid)
        summary = resolve_asset_summary(env, api_keys, aid)
        if summary:
            assets.append(summary)
        else:
            errors.append({"input": s, "reason": "not found"})
    return jsonify({"assets": assets, "errors": errors})


@bp.route("/api/asset/<asset_id>")
def api_asset_detail(asset_id):
    env = get_env()
    if not env["url"] or not env.get("api_keys"):
        return jsonify({"error": "Immich not configured"}), 503
    key_env = _key_env_for_asset(env, asset_id)
    try:
        resp = requests.get(env["url"] + f"/api/assets/{asset_id}",
                            headers=immich_headers(key_env), timeout=HTTP_TIMEOUT)
    except requests.RequestException as exc:
        return jsonify({"error": str(exc)}), 502
    if resp.status_code != 200:
        return jsonify({"error": f"Immich {resp.status_code}"}), resp.status_code
    asset = resp.json()
    info = asset.get("exifInfo") or {}

    size = info.get("fileSizeInByte") or 0
    try:
        size = int(size)
    except (TypeError, ValueError):
        size = 0
    duration = parse_duration(asset.get("duration"))
    width = info.get("exifImageWidth")
    height = info.get("exifImageHeight")

    owner = asset.get("owner") or {}
    owner_id = asset.get("ownerId") or owner.get("id")
    owner_name = owner.get("name") or owner_name_for(env, owner_id)

    albums = [{"id": a.get("id"), "name": a.get("albumName") or a.get("name")}
              for a in (asset.get("albums") or [])]
    people = [{"id": p.get("id"), "name": p.get("name")}
              for p in (asset.get("people") or [])]
    tags = [t.get("name") for t in (asset.get("tags") or []) if t.get("name")]

    with _state_lock:
        job = _jobs.get(asset_id)
        job_status = {
            "status": job["status"] if job else "idle",
            "progress": job["progress"] if job else 0.0,
            "log": job["log"] if job else "",
        }

    return jsonify({
        "id": asset.get("id"),
        "name": asset.get("originalFileName") or "",
        "original_path": asset.get("originalPath") or "",
        "mime_type": asset.get("originalMimeType") or info.get("mimeType") or "",
        "checksum": asset.get("checksum") or "",
        "size": size,
        "size_human": human_size(size),
        "duration": duration,
        "duration_human": human_duration(duration),
        "exif": {
            "codec": asset_codec(asset),
            "resolution": f"{width}x{height}" if width and height else "",
            "width": width,
            "height": height,
            "bitrate": (info.get("bitrate") or info.get("bitRate")
                        or (average_bitrate(size, duration)
                            if asset.get("type") == "VIDEO" else None)),
            "fps": info.get("fps") or info.get("framerate"),
            "make": info.get("make"),
            "model": info.get("model"),
            "lens": info.get("lensModel"),
            "lat": info.get("latitude"),
            "lon": info.get("longitude"),
            "city": info.get("city"),
            "country": info.get("country"),
            "orientation": info.get("orientation"),
        },
        "owner": {"id": owner_id, "name": owner_name, "email": owner.get("email") or ""},
        "albums": albums,
        "people": people,
        "tags": tags,
        "is_favorite": bool(asset.get("isFavorite")),
        "is_archived": bool(asset.get("isArchived")),
        "is_trashed": bool(asset.get("isTrashed")),
        "created_at": asset.get("fileCreatedAt") or asset.get("createdAt"),
        "updated_at": asset.get("updatedAt"),
        "job_status": job_status,
    })


# --------------------------------------------------------------------------- #
# Routes: users
# --------------------------------------------------------------------------- #

@bp.route("/api/users")
def api_users():
    env = get_env()
    users = fetch_users(env)
    return jsonify({"users": users})


@bp.route("/api/keys")
def api_key_owners():
    """Owner user of each configured API key, for the per-key library selector."""
    env = get_env()
    return jsonify({"owners": fetch_key_owners(env)})


@bp.route("/api/keys/<int:key_idx>/avatar")
def api_key_owner_avatar(key_idx):
    """Profile picture of an API key's owner, fetched with that same key."""
    env = get_env()
    api_keys = env.get("api_keys") or []
    if not env["url"] or not 0 <= key_idx < len(api_keys):
        return Response("Unknown key", status=404)
    owner = next((o for o in fetch_key_owners(env) if o["key_idx"] == key_idx), None)
    if not owner or not owner["id"] or not owner.get("has_avatar"):
        return Response("No profile picture", status=404)
    key_env = {**env, "api_key": api_keys[key_idx]}
    try:
        resp = requests.get(env["url"] + f"/api/users/{owner['id']}/profile-image",
                            headers={**immich_headers(key_env), "Accept": "image/*"},
                            timeout=HTTP_TIMEOUT)
    except requests.RequestException:
        return Response("Profile picture unavailable", status=502)
    if resp.status_code != 200:
        return Response("Profile picture unavailable", status=502)
    result = Response(resp.content,
                      content_type=resp.headers.get("Content-Type", "image/jpeg"))
    # The UI adds the owner's profileChangedAt as ?v=, so a new picture gets a new URL.
    result.headers["Cache-Control"] = "private, max-age=86400"
    return result


# --------------------------------------------------------------------------- #
# Routes: thumbnail & download proxies
# --------------------------------------------------------------------------- #

@bp.route("/api/thumbnail/<asset_id>")
def api_thumbnail(asset_id):
    env = get_env()
    if not env["url"] or not env.get("api_keys"):
        return Response("Not configured", status=503)
    key_env = _key_env_for_asset(env, asset_id)
    size = request.args.get("size", "preview")
    try:
        resp = requests.get(env["url"] + f"/api/assets/{asset_id}/thumbnail",
                            headers=immich_headers(key_env), params={"size": size},
                            stream=True, timeout=HTTP_TIMEOUT)
    except requests.RequestException:
        return Response("Thumbnail unavailable", status=502)
    if resp.status_code != 200:
        return Response("Thumbnail unavailable", status=502)
    content_type = resp.headers.get("Content-Type", "image/jpeg")
    return Response(stream_with_context(resp.iter_content(chunk_size=65536)),
                    content_type=content_type)


@bp.route("/api/playback/<asset_id>")
def api_playback(asset_id):
    """Stream a video for in-browser viewing. Immich serves its web-friendly
    transcode when it has one and the original otherwise. Range is passed
    through both ways so the player can seek without fetching the whole file.
    """
    env = get_env()
    if not env["url"] or not env.get("api_keys"):
        return Response("Not configured", status=503)
    key_env = _key_env_for_asset(env, asset_id)

    headers = {**immich_headers(key_env), "Accept": "*/*"}
    if request.headers.get("Range"):
        headers["Range"] = request.headers["Range"]
    url = env["url"] + f"/api/assets/{asset_id}/video/playback"
    try:
        upstream = requests.get(url, headers=headers, stream=True,
                                timeout=(HTTP_TIMEOUT, 600))
    except requests.RequestException as exc:
        return Response(f"Playback failed: {exc}", status=502)
    if upstream.status_code not in (200, 206):
        status = upstream.status_code
        upstream.close()
        return Response(f"Immich {status}", status=status)

    passthrough = {name: upstream.headers[name]
                   for name in ("Accept-Ranges", "Content-Length", "Content-Range")
                   if upstream.headers.get(name)}
    result = Response(stream_with_context(upstream.iter_content(chunk_size=1024 * 1024)),
                      status=upstream.status_code,
                      content_type=upstream.headers.get("Content-Type", "video/mp4"),
                      headers=passthrough)
    # Players abandon range requests constantly while seeking. Release the
    # upstream connection as soon as the client goes away.
    result.call_on_close(upstream.close)
    return result


@bp.route("/api/download/<asset_id>")
def api_download(asset_id):
    env = get_env()
    if not env["url"] or not env.get("api_keys"):
        return Response("Not configured", status=503)
    key_env = _key_env_for_asset(env, asset_id)

    filename = request.args.get("name")
    if not filename:
        try:
            meta = requests.get(env["url"] + f"/api/assets/{asset_id}",
                                headers=immich_headers(key_env), timeout=HTTP_TIMEOUT)
            if meta.status_code == 200:
                filename = meta.json().get("originalFileName")
        except requests.RequestException:
            filename = None
    filename = filename or f"{asset_id}.bin"

    url = env["url"] + f"/api/assets/{asset_id}/original"
    try:
        upstream = requests.get(url, headers=immich_headers(key_env), stream=True, timeout=600)
    except requests.RequestException as exc:
        return Response(f"Download failed: {exc}", status=502)
    if upstream.status_code != 200:
        return Response(f"Immich {upstream.status_code}", status=upstream.status_code)

    content_type = upstream.headers.get("Content-Type", "application/octet-stream")
    headers = {"Content-Disposition": f'attachment; filename="{filename}"'}
    if upstream.headers.get("Content-Length"):
        headers["Content-Length"] = upstream.headers["Content-Length"]

    return Response(stream_with_context(upstream.iter_content(chunk_size=1024 * 1024)),
                    content_type=content_type, headers=headers)


# --------------------------------------------------------------------------- #
# Routes: queue management
# --------------------------------------------------------------------------- #

def _clamp_threads(value):
    """Clamp a requested CPU-thread count to [1, cpu_count()].

    Returns None (encoder default = all cores) when unset, unparseable, or <= 0,
    so the client's "0 = auto/all" sentinel never collapses to a single core.
    Also caps a stale/oversized value to the detected core count.
    """
    if value is None:
        return None
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    if n <= 0:
        return None
    return min(n, cpu_count())


@bp.route("/api/enqueue", methods=["POST"])
def api_enqueue():
    env = get_env()
    body = request.get_json(silent=True) or {}
    ids = body.get("ids") or []
    if not isinstance(ids, list):
        ids = []

    # Per-asset media overrides (id → media). Assets added by link/ID can be a
    # different type than the current browse mode, so each job uses its own type.
    medias = body.get("medias") if isinstance(body.get("medias"), dict) else {}
    default_media = norm_media(body.get("media"))
    photo_format = body.get("photo_format", "jpeg")
    if photo_format not in ("jpeg", "jxl"):
        return jsonify({"error": "Photo format must be jpeg or jxl"}), 400
    photo_jxl_distance = body.get("photo_jxl_distance", 0)
    if (isinstance(photo_jxl_distance, bool)
            or not isinstance(photo_jxl_distance, (int, float))
            or not 0 <= photo_jxl_distance <= 25):
        return jsonify({"error": "JPEG XL distance must be a number from 0 to 25"}), 400
    photo_jxl_effort = body.get("photo_jxl_effort", 7)
    if (isinstance(photo_jxl_effort, bool)
            or not isinstance(photo_jxl_effort, int)
            or not 1 <= photo_jxl_effort <= 9):
        return jsonify({"error": "JPEG XL effort must be a whole number from 1 to 9"}), 400
    tag_replaced = body.get("tag_replaced", False)
    if not isinstance(tag_replaced, bool):
        return jsonify({"error": "tag_replaced must be true or false"}), 400
    try:
        tag_name = clean_tag_name(body.get("tag_name")) if tag_replaced else ""
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    photo_max_mp = body.get("photo_max_mp")
    if photo_max_mp is not None and (isinstance(photo_max_mp, bool)
                                     or not isinstance(photo_max_mp, (int, float))
                                     or not 0 <= photo_max_mp < float("inf")):
        return jsonify({"error": "Max megapixels must be a number of 0 or more"}), 400
    photo_jpeg_chroma = body.get("photo_jpeg_chroma", "source")
    if photo_jpeg_chroma not in ("source", "444", "420"):
        return jsonify({"error": "JPEG chroma must be source, 444 or 420"}), 400

    params = {
        "media": default_media,
        "encoder": body.get("encoder", "x265"),
        "quality": body.get("quality", 24),
        "photo_target_savings": body.get("photo_target_savings", 40),
        "photo_format": photo_format,
        "photo_jxl_distance": photo_jxl_distance,
        "photo_jxl_effort": photo_jxl_effort,
        "photo_max_mp": photo_max_mp or None,
        "photo_jpeg_chroma": photo_jpeg_chroma,
        "compress_raw": bool(body.get("compress_raw", False)),
        "preset": body.get("preset", "medium"),
        "threads": _clamp_threads(body.get("threads")),
        "resolution": body.get("resolution", "original"),
        "motion_action": body.get("motion_action", "remove"),
        "skip_codecs": body.get("skip_codecs", "hevc,av1"),
        "min_savings": body.get("min_savings", 10),
        "tag_name": tag_name,
        "replace": bool(body.get("replace", True)),
        "confirm": bool(body.get("confirm", True)),
        "download_only": bool(body.get("download_only", False)),
        "backup_dir": (body.get("backup_dir") or "").strip() or BACKUP_DIR,
    }

    added = []
    for asset_id in ids:
        # Only accept genuine Immich asset UUIDs — ids flow into filesystem
        # paths and upstream URLs in the worker, so reject anything else.
        if not asset_id or not UUID_RE.fullmatch(str(asset_id)):
            continue
        with _state_lock:
            existing = _jobs.get(asset_id)
            if scheduler.has_task(asset_id) or (
                existing and existing["status"] in statuses.UNSETTLED
            ):
                continue
            job_params = dict(params)
            if asset_id in medias:
                job_params["media"] = norm_media(medias.get(asset_id))
            job_params["name"] = body.get("names", {}).get(asset_id, asset_id) if isinstance(body.get("names"), dict) else asset_id
            sizes = body.get("sizes")
            job_params["size"] = sizes.get(asset_id) if isinstance(sizes, dict) else None
            with _asset_key_lock:
                job_params["_key_idx"] = _asset_key_map.get(asset_id, 0)
            _jobs[asset_id] = new_job(asset_id, job_params)
            if asset_id not in _queue_order:
                _queue_order.append(asset_id)
        schedule_job(asset_id)
        added.append(asset_id)

    broadcast_queue_update()
    return jsonify({"added": added})


@bp.route("/api/cancel/<asset_id>", methods=["POST"])
def api_cancel(asset_id):
    with _state_lock:
        job = _jobs.get(asset_id)
        if not job:
            return jsonify({"ok": False, "error": "Unknown job"}), 404
        status = job["status"]
        if status not in statuses.CANCELLABLE:
            return jsonify({"ok": False, "error": "Job not cancellable"}), 409
        job["_cancel"] = True
        if status == "queued":
            job["status"] = "cancelled"
            job["log"] = "Cancelled"
        else:
            job["log"] = "Cancellation requested…"
    if status == "queued":
        scheduler.cancel_pending(asset_id)
        scheduler.release_assets(asset_id)
        persist_if_terminal(asset_id)
    else:
        kill_proc(asset_id)   # stop the running encode; the worker sets 'cancelled'
    emit_job_update(asset_id)
    broadcast_queue_update()
    return jsonify({"ok": True})


def _claim_confirmation(env_base, asset_id):
    """Claim a review for queued replacement so it can only be confirmed once.

    Returns (work, None, None), where work performs the replacement, or
    (None, error, status) when the job cannot be confirmed.
    """
    with _state_lock:
        job = _jobs.get(asset_id)
        if not job:
            return None, "Unknown job", 404
        if job["status"] != "review":
            return None, "Job not awaiting confirmation", 409
        media = job.get("media")
        key_idx = job.get("_key_idx", 0)
        tag_name = job.get("tag_name", "")
        if media == "motionphoto":
            motion_action = job.get("motion_action", "remove")
            video_id = job.get("_video_id")
            video_name = job.get("_video_name") or job.get("name") or asset_id
            video_size = job.get("old_size") or 0
            out_path = job.get("_out_path")
            new_size = job.get("new_size")
            savings = job.get("savings")
            job["status"] = "queued_replace"
            job["log"] = ("Confirmed – motion video will be recompressed"
                          if motion_action == "recompress"
                          else "Confirmed – motion video will be removed")
        else:
            out_path = job.get("_out_path")
            # Format conversions use the filename and MIME set during encoding.
            name = job.get("_upload_name") or job.get("name") or asset_id
            old_size = job.get("old_size")
            new_size = job.get("new_size")
            savings = job.get("savings")
            codec = job.get("codec")
            mime = job.get("_output_mime") or ("image/jpeg" if media == "image" else "video/mp4")
            job["status"] = "queued_replace"
            job["log"] = "Confirmed – original will be replaced"
        job["_confirmed"] = True
    env = env_for_key(env_base, key_idx)
    emit_job_update(asset_id)

    if media != "motionphoto":
        work = partial(do_replace, env, asset_id, name, out_path, old_size,
                       new_size, savings, codec, mime=mime, tag_name=tag_name)
    elif motion_action == "recompress":
        work = partial(do_recompress_motion, env, asset_id, video_id, out_path,
                       video_name, video_size, new_size, savings)
    else:
        work = partial(do_strip_motion, env, asset_id, video_id, video_name, video_size)
    return work, None, None


@bp.route("/api/confirm/<asset_id>", methods=["POST"])
def api_confirm(asset_id):
    """Confirm a reviewed job and replace the original on Immich (async)."""
    work, error, status = _claim_confirmation(get_env(), asset_id)
    if error:
        return jsonify({"ok": False, "error": error}), status
    broadcast_queue_update()
    schedule_confirmation(asset_id, work)
    return jsonify({"ok": True})


@bp.route("/api/confirm-all", methods=["POST"])
def api_confirm_all():
    """Submit only the reviews explicitly confirmed by the client.

    A job that reached review after the user decided is not replaced unseen.
    All replacements use the global scheduler and its concurrency limit.
    """
    ids = (request.get_json(silent=True) or {}).get("ids")
    if not isinstance(ids, list):
        return jsonify({"ok": False, "error": "ids must be a list"}), 400
    env = get_env()
    claimed, skipped = [], []
    for asset_id in dict.fromkeys(ids):
        if not isinstance(asset_id, str) or not UUID_RE.fullmatch(asset_id):
            skipped.append(asset_id)
            continue
        work, error, _ = _claim_confirmation(env, asset_id)
        if error:
            skipped.append(asset_id)
            continue
        update_job(asset_id, log="Confirmed, waiting for its turn")
        emit_job_update(asset_id)
        claimed.append((asset_id, work))
    if claimed:
        broadcast_queue_update()
        for asset_id, work in claimed:
            schedule_confirmation(asset_id, work)
    return jsonify({"ok": True, "confirmed": [asset_id for asset_id, _ in claimed],
                    "skipped": skipped})


@bp.route("/api/discard/<asset_id>", methods=["POST"])
def api_discard(asset_id):
    """Discard a reviewed/encoded result without replacing the original."""
    with _state_lock:
        job = _jobs.get(asset_id)
        if not job:
            return jsonify({"ok": False, "error": "Unknown job"}), 404
        if job["status"] not in ("review", "encoded"):
            return jsonify({"ok": False, "error": "Nothing to discard"}), 409
        out_path = job.get("_out_path")
        backup_path = job.get("_backup_path")
        motion_files = (job.get("_motion_out_path"), job.get("_motion_backup_path"))
        job["status"] = "discarded"
        job["log"] = "Discarded – original unchanged"
        job["_out_path"] = None
        job["_backup_path"] = None
        job["_motion_out_path"] = job["_motion_backup_path"] = None
    cleanup_encoded_file(out_path)
    if backup_path:
        cleanup_temp(backup_path)
    cleanup_temp(*motion_files)
    scheduler.release_assets(asset_id)
    persist_if_terminal(asset_id)
    emit_job_update(asset_id)
    broadcast_queue_update()
    return jsonify({"ok": True})


@bp.route("/api/preview/<asset_id>")
def api_preview(asset_id):
    """Stream the encoded result of a reviewed/encoded job for in-browser playback.
    `?part=motion` picks the recompressed motion video of a Photos tab job."""
    motion = request.args.get("part") == "motion"
    with _state_lock:
        job = _jobs.get(asset_id)
        out_path = job.get("_motion_out_path" if motion else "_out_path") if job else None
        media = job.get("media") if job and not motion else "video"
        output_mime = job.get("_output_mime") if job else None
    if not out_path or not os.path.isfile(out_path):
        return Response("Preview unavailable", status=404)
    if media == "image":
        if output_mime == "image/jxl":
            preview_path = image_preview_path(out_path)
            if not os.path.isfile(preview_path):
                return Response("Preview unavailable", status=404)
            return send_file(preview_path, mimetype="image/png", conditional=True,
                             download_name=f"{asset_id}_preview.png")
        return send_file(out_path, mimetype="image/jpeg", conditional=True,
                         download_name=f"{asset_id}_preview.jpg")
    return send_file(out_path, mimetype="video/mp4", conditional=True,
                     download_name=f"{asset_id}_preview.mp4")


@bp.route("/api/clear", methods=["POST"])
def api_clear():
    removed = []
    outputs = []
    with _state_lock:
        for asset_id in list(_jobs.keys()):
            if (
                _jobs[asset_id]["status"] in statuses.FINISHED
                and asset_id not in scheduler.active_jobs()
            ):
                outputs.append(_jobs[asset_id].get("_out_path"))
                del _jobs[asset_id]
                if asset_id in _queue_order:
                    _queue_order.remove(asset_id)
                removed.append(asset_id)
    for out_path in outputs:
        if out_path:
            cleanup_temp(image_preview_path(out_path))
    db_delete_jobs(removed)   # also drop them from the persisted history
    broadcast_queue_update()
    return jsonify({"removed": removed})


@bp.route("/api/jobs")
def api_jobs():
    with _state_lock:
        queue_ids = [
            aid
            for aid in _queue_order
            if aid in _jobs and _jobs[aid]["status"] in statuses.IN_QUEUE
        ]
        jobs = {aid: public_job(job) for aid, job in _jobs.items()}
        active = scheduler.active_jobs()
        revision = next(_job_updates)
    return jsonify(
        {
            "active": active[0] if active else None,
            "active_ids": active,
            "concurrent_jobs": scheduler.concurrency(),
            "revision": revision,
            "session_id": _server_session,
            "queue": queue_ids,
            "stats": compute_stats(),
            "jobs": jobs,
        }
    )


@bp.route("/api/settings", methods=["GET", "PUT"])
def api_settings():
    if request.method == "GET":
        return jsonify({"concurrent_jobs": scheduler.concurrency()})
    body = request.get_json(silent=True)
    value = body.get("concurrent_jobs") if isinstance(body, dict) else None
    try:
        scheduler.save_concurrency(value)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except sqlite3.Error:
        return jsonify(
            {"error": "Could not save server settings. Check the database and retry."}
        ), 503
    broadcast_queue_update()
    return jsonify({"concurrent_jobs": value})


# --------------------------------------------------------------------------- #
# Routes: SSE
# --------------------------------------------------------------------------- #

@bp.route("/api/events")
def api_events():
    def stream():
        q = queue.Queue(maxsize=1000)
        with _sub_lock:
            _subscribers.append(q)
        try:
            yield f"event: connected\ndata: {json.dumps({'ts': utcnow_iso()})}\n\n"
            last_heartbeat = time.time()
            while True:
                try:
                    event, data = q.get(timeout=15)
                    yield f"event: {event}\ndata: {data}\n\n"
                except queue.Empty:
                    pass
                now = time.time()
                if now - last_heartbeat >= 15:
                    yield ": keepalive\n\n"
                    last_heartbeat = now
        finally:
            with _sub_lock:
                if q in _subscribers:
                    _subscribers.remove(q)

    return Response(stream_with_context(stream()), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache",
                             "X-Accel-Buffering": "no",
                             "Connection": "keep-alive"})
