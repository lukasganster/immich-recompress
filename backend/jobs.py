"""Job lifecycle: queue-state mutators, SSE broadcast, the encode/transcode
pipeline, the background worker and the DB persistence bridges.
"""
import json
import os
import queue
import re
import shutil
import subprocess
import time
from typing import Callable, Optional

from werkzeug.utils import secure_filename

from backend.config import (
    BACKUP_DIR, JPEG_PHOTO_EXTS, RAW_PHOTO_EXTS, TERMINAL_STATES,
    WORK_DIR, get_env, human_duration, human_size, utcnow_iso,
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
    is_cancelled,
    register_proc,
    run_killable,
    unregister_proc,
)
from backend.db import db_load_jobs, db_save_job
from backend import photo_convert, scheduler, statuses
from backend.media import (
    append_csv_log, build_cjxl_cmd, build_ffmpeg_image_cmd, build_handbrake_cmd,
    ffprobe_info, has_free_space, image_preview_path, jpeg_pix_fmt, probe_image,
)
from backend.immich_api import (
    asset_codec, capture_metadata_fields, copy_asset_metadata, copy_asset_tags, download_original,
    env_for_asset_verified, env_for_key, fetch_asset, get_asset_meta,
    get_asset_tag_ids, immich_headers, probe_original_codec, set_live_photo_link,
    trash_asset, update_asset, upload_new_asset,
    add_asset_tags, upsert_tag,
)

def broadcast(event, data):
    """Send an SSE event to all connected subscribers."""
    payload = (event, json.dumps(data))
    with _sub_lock:
        targets = list(_subscribers)
    for q in targets:
        try:
            q.put_nowait(payload)
        except queue.Full:
            pass


def broadcast_queue_update():
    broadcast("queue_update", {"ts": utcnow_iso()})




def new_job(asset_id, params):
    return {
        "id": asset_id,
        "revision": next(_job_updates),
        "name": params.get("name", asset_id),
        "size": params.get("size"),
        "status": "queued",
        "progress": 0.0,
        "log": "",
        "skip_reason": None,
        "codec": None,
        "new_codec": None,
        "new_id": None,
        "old_size": None,
        "new_size": None,
        "savings": None,
        "savings_human": None,
        "confirm": params.get("confirm", True),
        "media": params.get("media", "video"),
        "encoder": params.get("encoder", "x265"),
        "quality": params.get("quality", 24),
        "photo_target_savings": params.get("photo_target_savings", 40),
        "photo_format": params.get("photo_format", "jpeg"),
        "photo_jxl_distance": params.get("photo_jxl_distance", 0),
        "photo_jxl_effort": params.get("photo_jxl_effort", 7),
        "photo_max_mp": params.get("photo_max_mp"),
        "photo_jpeg_chroma": params.get("photo_jpeg_chroma", "source"),
        "pixel_path": None,
        "motion_note": None,
        "still_kept": False,
        "video_old_size": None,
        "video_new_size": None,
        "_video_note": None,
        "_motion_out_path": None,
        "_motion_backup_path": None,
        "compress_raw": params.get("compress_raw", False),
        "preset": params.get("preset", "medium"),
        "threads": params.get("threads"),
        "resolution": params.get("resolution", "original"),
        "motion_action": params.get("motion_action", "remove"),
        "skip_codecs": params.get("skip_codecs", "hevc,av1"),
        "min_savings": params.get("min_savings", 10),
        "tag_name": params.get("tag_name", ""),  # empty: do not tag
        "replace": params.get("replace", True),
        "download_only": params.get("download_only", False),
        "backup_dir": params.get("backup_dir") or BACKUP_DIR,
        "started_at": None,
        "_cancel": False,
        "_out_path": None,
        "_backup_path": None,
        "_upload_name": None,
        "_output_mime": None,
        "_video_id": None,
        "_video_name": None,
    }


def public_job(job):
    """Return a job dict without private fields for API responses."""
    return {k: v for k, v in job.items() if not k.startswith("_")}


def update_job(asset_id, **changes):
    with _state_lock:
        job = _jobs.get(asset_id)
        if not job:
            return None
        job.update(changes)
        job["revision"] = next(_job_updates)
        snapshot = public_job(job)
    return snapshot


def emit_job_update(asset_id):
    with _state_lock:
        job = _jobs.get(asset_id)
        if not job:
            return
        job["revision"] = next(_job_updates)
        data = {
            "id": asset_id,
            "status": job["status"],
            "progress": job["progress"],
            "log": job["log"],
            "skip_reason": job.get("skip_reason"),
            "new_size": job["new_size"],
            "savings": job["savings"],
            "revision": job["revision"],
            "session_id": _server_session,
        }
    data["running"] = asset_id in scheduler.active_jobs()
    broadcast("job_update", data)


def _download_for_job(
    env: dict,
    job_id: str,
    asset_id: str,
    dest: str,
    total_size: Optional[int] = None,
    label: str = "Downloading original",
) -> tuple[bool, str]:
    """Report progress to the owning job, including a Live Photo's still ID."""

    def report(downloaded: int, total: Optional[int]) -> None:
        progress = min(100.0, round(downloaded / total * 100, 1)) if total else 0.0
        amount = (
            f"{human_size(downloaded)} of {human_size(total)}"
            if total
            else f"{human_size(downloaded)} downloaded"
        )
        update_job(job_id, progress=progress, log=f"{label} · {amount}")
        emit_job_update(job_id)

    return download_original(env, asset_id, dest, progress_callback=report,
                             total_size=total_size, job_id=job_id)


def compute_stats():
    stats = {"queued": 0, "active": 0, "review": 0, "done": 0,
             "skipped": 0, "error": 0, "saved_bytes": 0}
    with _state_lock:
        for job in _jobs.values():
            status = job["status"]
            if status in statuses.WAITING:
                stats["queued"] += 1
            elif status in statuses.RUNNING:
                stats["active"] += 1
            elif status == "review":
                stats["review"] += 1
            elif status in statuses.SUCCEEDED:
                stats["done"] += 1
            elif status == "skipped":
                stats["skipped"] += 1
            elif status == "error":
                stats["error"] += 1
            # Only count savings for assets that were actually replaced on the
            # server. Skipped (low savings) and encoded-but-not-replaced jobs
            # carry a savings figure but did not change anything upstream.
            if status == "done" and job.get("savings"):
                try:
                    stats["saved_bytes"] += int(job["savings"])
                except (TypeError, ValueError):
                    pass
    return stats


# skip_reason is the short label the UI shows beside "skipped"; the log
# carries the full sentence.
_CODEC_LABELS = {"hevc": "HEVC", "h264": "H.264", "av1": "AV1", "vp9": "VP9"}


def codec_label(codec):
    return _CODEC_LABELS.get(codec.lower(), codec.upper())


def savings_shortfall(savings, savings_pct, min_savings):
    """Return (log, skip_reason) for an output that did not save enough."""
    if savings <= 0:
        return "Output is not smaller than the original", "not smaller"
    return (f"Savings {savings_pct:.1f}% < {min_savings}%",
            f"<{float(min_savings):g}% saved")


def skip_listed_codec(asset_id, name, codec, skip_codecs, old_size):
    """Skip the job if its source codec is on the skip list; True if skipped."""
    if not codec or codec.lower() not in skip_codecs:
        return False
    label = codec_label(codec)
    update_job(asset_id, status="skipped", codec=codec, old_size=old_size,
               skip_reason=label, log=f"Source is already {label}, which is on the skip list "
                   "(Skip Codecs in Video settings)")
    emit_job_update(asset_id)
    append_csv_log([utcnow_iso(), asset_id, name, codec, old_size, None, None, "skipped"])
    return True




def persist_if_terminal(asset_id):
    """Write a job to the DB once it reaches a terminal (finished) state."""
    with _state_lock:
        job = _jobs.get(asset_id)
        snap = dict(job) if job and job.get("status") in TERMINAL_STATES else None
    if snap:
        db_save_job(snap)


def load_persisted_jobs():
    """Restore finished jobs from the DB into memory on startup."""
    for r in db_load_jobs():
        aid = r.get("id")
        if not aid or r.get("status") not in TERMINAL_STATES:
            continue
        job = new_job(aid, {"name": r.get("name") or aid,
                            "media": r.get("media") or "video"})
        for k in ("status", "old_size", "new_size", "savings",
                  "codec", "new_codec", "log", "skip_reason"):
            job[k] = r.get(k)
        if job.get("new_size") is not None and job.get("savings") is not None:
            job["savings_human"] = human_size(job["savings"])
        with _state_lock:
            _jobs[aid] = job
            if aid not in _queue_order:
                _queue_order.append(aid)




_PCT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*%")


def _parse_pct(line):
    """Extract a progress percentage (0–100 float) from a HandBrake output line.

    Reads the number attached to the ``%`` sign rather than the first number in
    the line: HandBrake's progress line is ``Encoding: task 1 of 1, 47.50 %``,
    so a naive "first number 0–100" scan would lock onto the ``1`` in "task 1 of
    1" and pin progress at 1%.
    """
    m = _PCT_RE.search(line)
    if not m:
        return None
    try:
        val = float(m.group(1))
    except ValueError:
        return None
    return val if 0.0 <= val <= 100.0 else None


def _progress_from_line(line):
    """Progress % for the bar, or None. Only HandBrake's *encode* phase counts.

    HandBrake's preview **scan** also runs 0→100% (``Scanning title 1 of 1,
    preview 10, 100.00 %``) and finishes before the encode starts, so counting it
    would slam the bar to 100% while the real work hasn't begun. Muxing/optimize
    and activity-log lines carry no encode percentage either.
    """
    if not line.lstrip().startswith("Encoding"):
        return None
    return _parse_pct(line)


def run_handbrake(cmd, asset_id, source_duration):
    """Run HandBrakeCLI, parsing progress from its output. Returns True on success.

    HandBrakeCLI writes the live ``Encoding: task 1 of 1, X %`` progress to
    *stdout*, and its activity log (plus any error detail) to *stderr*, so we
    merge stderr into stdout and read the combined stream — discarding stdout
    (as before) would mean never seeing real encode progress. Progress lines use
    \\r (carriage return), not \\n, so we read char-by-char and split on both.
    """
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, bufsize=0)
    except (OSError, ValueError):
        update_job(asset_id, log="Failed to start HandBrakeCLI")
        emit_job_update(asset_id)
        return False
    register_proc(asset_id, proc)   # so a running encode can be killed/cancelled

    last_emit = 0.0
    buf = ""
    while True:
        ch = proc.stdout.read(1)
        if not ch:
            break
        if ch in ("\r", "\n"):
            line = buf.strip()
            buf = ""
            if not line:
                continue
            pct = _progress_from_line(line)
            changes = {"log": line}
            if pct is not None:
                changes["progress"] = round(pct, 1)
            update_job(asset_id, **changes)
            now = time.time()
            if now - last_emit > 0.5:
                emit_job_update(asset_id)
                last_emit = now
        else:
            buf += ch

    # flush any remaining buffer (no trailing newline)
    if buf.strip():
        line = buf.strip()
        pct = _progress_from_line(line)
        changes = {"log": line}
        if pct is not None:
            changes["progress"] = round(pct, 1)
        update_job(asset_id, **changes)

    proc.wait()
    unregister_proc(asset_id)
    emit_job_update(asset_id)
    return proc.returncode == 0


def cleanup_temp(*paths):
    for p in paths:
        if p and os.path.isfile(p):
            try:
                os.remove(p)
            except OSError:
                pass


def cleanup_encoded_file(out_path):
    """Remove an encoded result together with its derived review preview."""
    if out_path:
        cleanup_temp(out_path, image_preview_path(out_path))


def record_backup(asset_id, backup_path):
    """Attach a backup to its job, or drop it if the job was cleared meanwhile."""
    if update_job(asset_id, _backup_path=backup_path) is None:
        cleanup_temp(backup_path)


def discard_backup(asset_id):
    """Delete a job's local original once Immich holds its replacement."""
    with _state_lock:
        job = _jobs.get(asset_id)
        backup_path = job.get("_backup_path") if job else None
        if job:
            job["_backup_path"] = None
    cleanup_temp(backup_path)


def _replace_error(asset_id, name, codec, old_size, new_size, savings, log, out_path=None):
    update_job(asset_id, status="error", log=log)
    emit_job_update(asset_id)
    append_csv_log([utcnow_iso(), asset_id, name, codec or "",
                    old_size, new_size, savings, "error"])
    cleanup_encoded_file(out_path)
    with _state_lock:
        motion_out = (_jobs.get(asset_id) or {}).get("_motion_out_path")
    cleanup_temp(motion_out)
    persist_if_terminal(asset_id)
    broadcast_queue_update()
    return False


def fail_replacement(asset_id, log):
    """Report a confirmed replacement that raised, with the same cleanup and
    CSV row as an ordinary replace error."""
    with _state_lock:
        job = dict(_jobs.get(asset_id) or {})
    name = job.get("_upload_name") or job.get("name") or asset_id
    return _replace_error(asset_id, name, job.get("codec"), job.get("old_size"),
                          job.get("new_size"), job.get("savings"), log,
                          job.get("_out_path"))


def _motion_link_error(env, image_id, reviewed_id):
    """Why a still's motion link can't be acted on, or "" when it is still the one
    this job was prepared and reviewed with. None is a link too: no motion video."""
    detail = fetch_asset(env, image_id)
    if not detail:
        return "Could not read the photo's motion link, nothing was changed"
    if (detail.get("livePhotoVideoId") or None) != (reviewed_id or None):
        return "The motion video changed since the review, nothing was changed"
    return ""


def _trash_uploads(env, *asset_ids):
    """Take uploads back after a later step failed. Returns what happened, naming
    any that stayed so they can be found."""
    left = [asset_id for asset_id in asset_ids if not trash_asset(env, asset_id)]
    if left:
        return f"could not trash the new upload, remove it by hand: {', '.join(left)}"
    return "new upload moved to trash"


def _drop_tag_scans():
    """Make browse scans that leave out tagged assets read the library again."""
    with _state_lock:
        _tagging.version += 1


TAG_POLL_SECONDS = 1.0
TAG_QUIET_SECONDS = 5.0
TAG_TIMEOUT_SECONDS = 180.0


def _wait_for_upload(env, asset_id):
    """Wait until Immich has read a new asset's file. Returns True/False."""
    started = time.monotonic()
    while time.monotonic() - started < TAG_TIMEOUT_SECONDS:
        if (fetch_asset(env, asset_id).get("exifInfo") or {}).get("modifyDate"):
            return True
        time.sleep(TAG_POLL_SECONDS)
    return False


def _tag_and_wait(env, asset_id, tag_id):
    """Tag an asset and wait until Immich is done with it. Returns an error, or
    None on success.

    A new tag makes Immich write the sidecar and then read the asset's metadata
    again. Another sidecar write at the same time can lose the tag, date and
    location. The API does not say when this is over, only that the asset was
    updated. So this waits for an update and then until no more follow, for longer
    on a slow server."""
    asset = fetch_asset(env, asset_id)
    updated_at = asset.get("updatedAt")
    if not updated_at:
        return "Could not read the asset to tag"
    if not add_asset_tags(env, asset_id, [tag_id]):
        return "Could not tag the asset"
    started = last_change = time.monotonic()
    quiet = None
    while time.monotonic() - started < TAG_TIMEOUT_SECONDS:
        time.sleep(TAG_POLL_SECONDS)
        asset = fetch_asset(env, asset_id)
        now = time.monotonic()
        if asset.get("updatedAt") not in (None, updated_at):
            updated_at, last_change = asset["updatedAt"], now
            quiet = quiet or max(TAG_QUIET_SECONDS, 2 * (now - started))
        elif asset and quiet and now - last_change >= quiet:
            if any(tag.get("id") == tag_id for tag in asset.get("tags") or []):
                return None
            return "Immich did not keep the tag"
    return "Immich did not finish tagging in time, the asset may still get the tag"


def do_replace(env, asset_id, name, out_path, old_size, new_size, savings, codec,
               mime="video/mp4", tag_name=""):
    """Replace an asset using Immich's current workflow (replaceAsset is deprecated):

      1. upload the compressed file as a NEW asset,
      2. copy metadata (albums / favorite / shared links / stack / sidecar) from
         the old asset to it via copyAsset, and its tags plus `tag_name` if set,
      3. restore the original capture date and location on the new asset,
      4. for a photo with a linked motion video: link it to the new asset, unless
         the motion setting is Remove,
      5. move the OLD asset to the trash (recoverable for the retention period),
      6. with Remove, trash the motion video too.

    copyAsset does not carry the live photo link. The old still's link is never
    cleared: Immich v3.4 refuses to unlink a clip it extracted from a motion
    photo, and unlinking would show the clip on the timeline. Two stills may
    share one clip, and emptying the trash keeps a clip another asset links.

    The original's capture date is set on the new asset so it keeps its place in
    the timeline. Returns True on success. Used by the worker and the confirm
    endpoint.
    """
    with _state_lock:
        job = dict(_jobs.get(asset_id) or {})
    motion_out = job.get("_motion_out_path") if job.get("media") == "image" else None
    video_id, keep_motion, motion_note = None, False, ""
    if motion_out and job.get("still_kept"):
        # The still didn't save enough: repoint it to the new clip, as the Live
        # Photos tab does. Immich runs no unlink guard when a link moves to another clip.
        video_id = job.get("_video_id")
        video_old, video_new = job.get("video_old_size") or 0, job.get("video_new_size") or 0
        return do_recompress_motion(env, asset_id, video_id, motion_out,
                                    job.get("_video_name") or f"{video_id}.mp4",
                                    video_old, video_new, video_old - video_new)
    if job.get("media") == "image":
        video_id = job.get("_video_id")
        error = _motion_link_error(env, asset_id, video_id)
        if error:
            return _replace_error(asset_id, name, codec, old_size, new_size, savings,
                                  error, out_path)
        keep_motion = job.get("motion_action", "remove") != "remove"
        if video_id:
            motion_note = (". Motion video kept (relinked)" if keep_motion
                           else ". Motion video removed (setting: Remove)")

    update_job(asset_id, status="replacing", log="Uploading compressed file…")
    emit_job_update(asset_id)
    if not out_path or not os.path.isfile(out_path):
        return _replace_error(asset_id, name, codec, old_size, new_size, savings,
                              "Encoded file missing", out_path)

    meta = get_asset_meta(env, asset_id)
    capture_fields = capture_metadata_fields(meta)
    if not capture_fields:
        return _replace_error(asset_id, name, codec, old_size, new_size, savings,
                              "Could not read original capture date", out_path)
    # Before the upload, so a failure leaves no second copy in the library.
    tag_id = upsert_tag(env, tag_name) if tag_name else None
    if tag_name and not tag_id:
        return _replace_error(asset_id, name, codec, old_size, new_size, savings,
                              f'Could not find or create the tag "{tag_name}" in Immich. '
                              "Nothing uploaded, original kept", out_path)
    new_id, status = upload_new_asset(env, out_path, name,
                                      meta.get("fileCreatedAt"),
                                      meta.get("fileModifiedAt"), mime)
    if not new_id:
        return _replace_error(asset_id, name, codec, old_size, new_size, savings,
                              f"Upload failed: {status}", out_path)
    if status not in ("created", None):
        # 'duplicate' → Immich already has this file; don't trash the original.
        return _replace_error(asset_id, name, codec, old_size, new_size, savings,
                              f"Upload detected as '{status}' – original NOT deleted", out_path)

    # Remember the new asset id so the UI can link to it (the original is trashed).
    update_job(asset_id, new_id=new_id)

    update_job(asset_id, log="Copying metadata (albums, favorite, …)…")
    emit_job_update(asset_id)
    # An original with tags already causes one tag request, which takes the new tag
    # along. Without tags it would be an extra sidecar write next to the one for
    # date and location below, and the two must not overlap.
    tag_alone = tag_id and not get_asset_tag_ids(env, asset_id)
    if not copy_asset_metadata(env, asset_id, new_id, None if tag_alone else tag_id):
        # New asset exists but metadata copy failed — leave the original intact.
        return _replace_error(asset_id, name, codec, old_size, new_size, savings,
                              "Metadata copy failed – new asset created, original kept", out_path)
    if tag_alone:
        update_job(asset_id, log="Tagging the new asset, waiting for Immich to finish…")
        emit_job_update(asset_id)
        error = ("Immich did not read the new asset in time" if not _wait_for_upload(env, new_id)
                 else _tag_and_wait(env, new_id, tag_id))
        if error:
            return _replace_error(asset_id, name, codec, old_size, new_size, savings,
                                  f"{error}. New asset created, original kept", out_path)
    if tag_id:
        _drop_tag_scans()

    update_job(asset_id, log="Restoring capture date and location…")
    emit_job_update(asset_id)
    if not update_asset(env, new_id, **capture_fields):
        return _replace_error(asset_id, name, codec, old_size, new_size, savings,
                              "Capture metadata update failed – new asset created, original kept",
                              out_path)

    link_to, uploaded = video_id, [new_id]
    if motion_out:
        update_job(asset_id, log="Uploading compressed motion video…")
        emit_job_update(asset_id)
        link_to, error = _upload_hidden_video(env, asset_id, motion_out,
                                              job.get("_video_name") or f"{video_id}.mp4",
                                              video_id)
        update_job(asset_id, new_id=new_id)
        if not link_to:
            return _replace_error(asset_id, name, codec, old_size, new_size, savings,
                                  f"Motion video: {error}; {_trash_uploads(env, new_id)}, "
                                  "original kept", out_path)
        uploaded.append(link_to)
        motion_note = ". Motion video recompressed and relinked"

    if video_id and keep_motion:
        update_job(asset_id, log="Linking the motion video to the new photo…")
        emit_job_update(asset_id)
        if not set_live_photo_link(env, new_id, link_to):
            # Nothing is trashed yet; take the new uploads back out of the timeline.
            return _replace_error(asset_id, name, codec, old_size, new_size, savings,
                                  "Could not link the motion video – "
                                  f"{_trash_uploads(env, *uploaded)}, original kept", out_path)

    update_job(asset_id, log="Moving original to trash…")
    emit_job_update(asset_id)
    if not trash_asset(env, asset_id):
        return _replace_error(asset_id, name, codec, old_size, new_size, savings,
                              "Could not move original to trash", out_path)
    if tag_id:
        _drop_tag_scans()  # again, for a scan that ran before the original was gone

    if video_id and (not keep_motion or motion_out):
        update_job(asset_id, log="Moving the old motion video to trash…")
        emit_job_update(asset_id)
        if not trash_asset(env, video_id):
            return _replace_error(asset_id, name, codec, old_size, new_size, savings,
                                  "Replaced, but the old motion video could not be deleted",
                                  out_path)

    # Before "done": a finished job can be cleared, which would lose the path.
    discard_backup(asset_id)
    if motion_out:
        cleanup_temp(motion_out, job.get("_motion_backup_path"))
    update_job(asset_id, status="done",
               log="Done – new asset created, original in trash" + motion_note)
    emit_job_update(asset_id)
    append_csv_log([utcnow_iso(), asset_id, name, codec or "",
                    old_size, new_size, savings, "done"])
    cleanup_encoded_file(out_path)
    persist_if_terminal(asset_id)
    broadcast_queue_update()
    return True


def do_strip_motion(env, image_id, video_id, name, video_size):
    """Strip a Live/motion photo's video: clear the still image's
    livePhotoVideoId, then trash the (hidden) motion-video asset. The still
    photo itself is untouched. Shared by the worker and the confirm endpoint.
    Returns True on success."""
    update_job(image_id, status="replacing", log="Removing motion link…")
    emit_job_update(image_id)
    if not video_id:
        return _replace_error(image_id, name, "MOTION", video_size, video_size, 0,
                              "No motion video linked")
    error = _motion_link_error(env, image_id, video_id)
    if error:
        return _replace_error(image_id, name, "MOTION", video_size, video_size, 0, error)
    if not set_live_photo_link(env, image_id, None):
        return _replace_error(image_id, name, "MOTION", video_size, video_size, 0,
                              "Could not remove motion link")
    update_job(image_id, log="Moving motion video to trash…")
    emit_job_update(image_id)
    if not trash_asset(env, video_id):
        return _replace_error(image_id, name, "MOTION", video_size, video_size, 0,
                              "Link removed, but video could not be deleted")
    discard_backup(image_id)
    update_job(image_id, status="done", new_size=0, savings=video_size,
               savings_human=human_size(video_size),
               log="Done – motion video removed, photo unchanged")
    emit_job_update(image_id)
    append_csv_log([utcnow_iso(), image_id, name, "MOTION",
                    video_size, 0, video_size, "done"])
    persist_if_terminal(image_id)
    broadcast_queue_update()
    return True


def _upload_hidden_video(env, job_id, out_path, video_name, old_video_id):
    """Upload a recompressed motion clip as a hidden asset dated like the old one.
    Returns (new_id, "") or (None, error)."""
    meta = get_asset_meta(env, old_video_id)
    new_id, status = upload_new_asset(env, out_path, video_name,
                                      meta.get("fileCreatedAt"),
                                      meta.get("fileModifiedAt"), "video/mp4")
    if not new_id:
        return None, f"Upload failed: {status}"
    if status not in ("created", None):
        return None, f"Upload detected as '{status}' – nothing changed"
    update_job(job_id, new_id=new_id)
    # Keep the motion video off the main timeline before changing the original.
    if not update_asset(env, new_id, visibility="hidden"):
        return None, (f"Could not hide uploaded video {new_id}; original kept. "
                      "Uploaded clip needs manual cleanup")
    return new_id, ""


def do_recompress_motion(env, image_id, old_video_id, out_path, video_name,
                         old_size, new_size, savings):
    """Replace a Live/motion photo's video with a recompressed one: upload the
    new clip as a hidden asset, repoint the still's livePhotoVideoId to it, then
    trash the old video. The still photo is untouched. Returns True on success."""
    update_job(image_id, status="replacing", log="Uploading compressed video…")
    emit_job_update(image_id)
    if not out_path or not os.path.isfile(out_path):
        return _replace_error(image_id, video_name, "MOTION", old_size, new_size, savings,
                              "Compressed video missing", out_path)
    error = _motion_link_error(env, image_id, old_video_id)
    if error:
        return _replace_error(image_id, video_name, "MOTION", old_size, new_size, savings,
                              error, out_path)

    new_id, error = _upload_hidden_video(env, image_id, out_path, video_name, old_video_id)
    if not new_id:
        return _replace_error(image_id, video_name, "MOTION", old_size, new_size, savings,
                              error, out_path)

    update_job(image_id, log="Linking new motion video…")
    emit_job_update(image_id)
    if not set_live_photo_link(env, image_id, new_id):
        # A request that timed out may still have been applied. Trash the new clip
        # only when the photo verifiably still points to the old one.
        note = (f"check the uploaded clip {new_id} by hand"
                if _motion_link_error(env, image_id, old_video_id)
                else _trash_uploads(env, new_id))
        return _replace_error(image_id, video_name, "MOTION", old_size, new_size, savings,
                              f"Could not link new video – {note}", out_path)

    update_job(image_id, log="Moving old video to trash…")
    emit_job_update(image_id)
    if not trash_asset(env, old_video_id):
        return _replace_error(image_id, video_name, "MOTION", old_size, new_size, savings,
                              "Linked, but old video could not be deleted", out_path)

    discard_backup(image_id)
    update_job(image_id, status="done", old_size=old_size, new_size=new_size, savings=savings,
               savings_human=human_size(savings),
               log="Done – motion video recompressed, photo unchanged")
    emit_job_update(image_id)
    append_csv_log([utcnow_iso(), image_id, video_name, "MOTION",
                    old_size, new_size, savings, "done"])
    cleanup_temp(out_path)
    persist_if_terminal(image_id)
    broadcast_queue_update()
    return True


_XMP_HEADER = b"http://ns.adobe.com/xap/1.0/\0"
# Marker and header of the segments that hold EXIF, XMP and IPTC.
_JPEG_METADATA = ((0xE1, b"Exif\0\0"), (0xE1, _XMP_HEADER),
                  (0xE1, b"http://ns.adobe.com/xmp/extension/\0"), (0xED, b"Photoshop 3.0\0"))


def _read_jpeg_metadata(path):
    """The raw EXIF, XMP and IPTC segments (marker+length+payload) of a JPEG, in
    order. Empty for another format, None when the JPEG's headers can't be read."""
    segments = []
    try:
        with open(path, "rb") as fh:
            if fh.read(2) != b"\xFF\xD8":          # SOI
                return segments
            while fh.read(1) == b"\xFF":
                while (marker := fh.read(1)) == b"\xFF":  # fill bytes
                    pass
                if marker in (b"\xDA", b"\xD9"):    # SOS / EOI -> no more headers
                    return segments
                length = fh.read(2)
                size = int.from_bytes(length, "big") - 2
                payload = fh.read(max(size, 0))
                if not marker or size < 0 or len(payload) < size:
                    return None
                if any(marker[0] == kind and payload.startswith(header)
                       for kind, header in _JPEG_METADATA):
                    segments.append(b"\xFF" + marker + length + payload)
    except OSError:
        pass
    return None


def _add_jpeg_metadata(path, segments):
    """Insert raw segments right after the SOI marker of a JPEG and read them back."""
    try:
        with open(path, "rb") as fh:
            data = fh.read()
        with open(path, "wb") as fh:
            fh.write(data[:2] + b"".join(segments) + data[2:])
    except OSError:
        return False
    return _read_jpeg_metadata(path) == segments


def _encode_ffmpeg_image(src, out, level, asset_id, pix_fmt="yuvj420p"):
    """Encode JPEG with ffmpeg at -q:v `level` (2..31, higher = smaller).
    Returns (ok, err_text)."""
    rc, output = run_killable(build_ffmpeg_image_cmd(src, out, level, pix_fmt), asset_id)
    if rc != 0 or not os.path.isfile(out) or os.path.getsize(out) == 0:
        tail = [ln for ln in output.splitlines() if ln.strip()]
        return False, (tail[-1] if tail else "ffmpeg failed")
    return True, ""


def _encode_sips_image(src, out, level, asset_id):
    """Encode JPEG with macOS `sips` at quality `level` (0..100, lower = smaller).
    Uses Apple's ImageIO, which reads JPEGs ffmpeg's mjpeg decoder rejects
    (e.g. Samsung panoramas) and preserves EXIF. Returns (ok, err_text)."""
    rc, output = run_killable(
        ["sips", "-s", "format", "jpeg", "-s", "formatOptions", str(level),
         src, "--out", out], asset_id)
    if rc != 0 or not os.path.isfile(out) or os.path.getsize(out) == 0:
        tail = [ln for ln in output.splitlines() if ln.strip()]
        return False, (tail[-1] if tail else "sips failed")
    return True, ""


# Quality levels ordered so that the encoded file gets *smaller* along the list
# (least compression first). Used for the binary search below.
_FFMPEG_LEVELS = list(range(2, 32))           # -q:v 2..31
_SIPS_LEVELS = list(range(98, 4, -3))         # sips quality 98,95,92,…,5


def _search_target_level(encode, levels, probe, target_size, asset_id, label, max_it=6):
    """Binary-search `levels` for the least-aggressive quality whose encoded size
    is <= target_size. Returns (index, "") or (None, err_text) if `encode` fails."""
    lo, hi = 0, len(levels) - 1
    best = None
    it = 0
    while lo <= hi and it < max_it:
        if is_cancelled(asset_id):
            return None, "Cancelled"
        mid = (lo + hi) // 2
        update_job(asset_id, progress=round(15 + 70 * it / max_it, 1),
                   log=f"Searching quality ({label})…")
        emit_job_update(asset_id)
        ok, err = encode(levels[mid], probe)
        if not ok:
            return None, err
        size = os.path.getsize(probe)
        if size <= target_size:
            best = mid            # meets target; try less compression (earlier idx)
            hi = mid - 1
        else:
            lo = mid + 1          # not enough savings; compress harder
        it += 1
    return (best if best is not None else len(levels) - 1), ""


def compress_image_to_target(src, out, old_size, target_pct, asset_id, pix_fmt="yuvj420p"):
    """Compress a JPEG so its size shrinks by roughly `target_pct` percent.

    Tries ffmpeg first (cross-platform); if ffmpeg can't decode the file, falls
    back to macOS `sips`. Binary-searches the quality for the least aggressive
    setting that still reaches the requested savings.

    Returns (ok, used_quality_label, achieved_pct).
    """
    have_ffmpeg = bool(shutil.which("ffmpeg"))
    have_sips = bool(shutil.which("sips"))
    if not have_ffmpeg and not have_sips:
        update_job(asset_id, log="Neither ffmpeg nor sips found – photo compression not possible")
        emit_job_update(asset_id)
        return False, None, 0.0

    try:
        target_pct = max(0.0, min(95.0, float(target_pct)))
    except (TypeError, ValueError):
        target_pct = 40.0
    target_size = old_size * (1.0 - target_pct / 100.0)

    metadata = _read_jpeg_metadata(src)   # ffmpeg drops it; re-add later

    probe = out + ".probe.jpg"

    # Encoder attempt order: ffmpeg (fast, portable) then sips (macOS fallback).
    attempts = []
    if have_ffmpeg:
        attempts.append(("ffmpeg", _FFMPEG_LEVELS,
                         lambda lvl, dst: _encode_ffmpeg_image(src, dst, lvl, asset_id, pix_fmt),
                         True))
    if have_sips:
        attempts.append(("sips", _SIPS_LEVELS,
                         lambda lvl, dst: _encode_sips_image(src, dst, lvl, asset_id), False))

    last_err = "Compression failed"
    for name, levels, encode, needs_metadata in attempts:
        idx, err = _search_target_level(encode, levels, probe, target_size,
                                        asset_id, name)
        if idx is None:
            last_err = err           # this encoder failed; try the next one
            if is_cancelled(asset_id):
                break                # don't fall through to the next encoder
            continue
        update_job(asset_id, progress=92.0, log=f"Finale Kompression ({name})")
        emit_job_update(asset_id)
        ok, err = encode(levels[idx], out)
        if not ok:
            last_err = err
            continue
        if needs_metadata and (metadata is None or not _add_jpeg_metadata(out, metadata)):
            last_err = "The metadata could not be copied to the new file"
            continue
        cleanup_temp(probe)
        new_size = os.path.getsize(out)
        achieved = (1.0 - new_size / old_size) * 100.0 if old_size else 0.0
        update_job(asset_id, progress=100.0)
        emit_job_update(asset_id)
        return True, f"{name} q{levels[idx]}", achieved

    cleanup_temp(probe)
    update_job(asset_id, log="Kompression: " + last_err)
    emit_job_update(asset_id)
    return False, None, 0.0


def _encode_jxl_image(src, out, asset_id, threads=None, preview=True, distance=0, effort=7,
                      pixels=False):
    """Encode JPEG, or a decoded PNG when `pixels` is set, to JPEG XL,
    optionally rendering the result for review."""
    # cjxl ignores --lossless_jpeg for non-JPEG input and defaults to a lossy
    # pixel encode. Check the actual file before promising JPEG reconstruction.
    try:
        with open(src, "rb") as source:
            if not pixels and source.read(2) != b"\xff\xd8":
                return False, "JPEG XL requires JPEG file contents"
    except OSError as exc:
        return False, str(exc)
    xmp_path = out + ".xmp"
    # High effort can take many minutes on a large photo. Like HandBrake, cjxl
    # has no time limit and stops when the job is cancelled.
    commands = [(build_cjxl_cmd(src, out, threads, distance=distance, effort=effort), None)]
    if pixels:
        commands[0][0].append("--container=1")  # exiftool only writes into a boxed file
    elif distance > 0:
        # cjxl carries over the EXIF of a JPEG it decodes, but not its XMP.
        metadata = _read_jpeg_metadata(src)
        if metadata is None:
            return False, "Could not read the metadata of the original"
        xmp = next((segment[4 + len(_XMP_HEADER):] for segment in metadata
                    if segment[4:].startswith(_XMP_HEADER)), None)
        if xmp:
            try:
                with open(xmp_path, "wb") as fh:
                    fh.write(xmp)
            except OSError as exc:
                return False, str(exc)
            commands[0][0].extend(["-x", f"xmp={xmp_path}"])
    if preview:
        commands.append((["djxl", out, image_preview_path(out)], 300))
    for cmd, timeout in commands:
        rc, output = run_killable(cmd, asset_id, timeout=timeout)
        cleanup_temp(xmp_path)
        if rc != 0 or is_cancelled(asset_id):
            tail = [line for line in output.splitlines() if line.strip()]
            # Killed from outside, usually by the kernel when memory runs out. The
            # last output line would then only be cjxl's normal start message.
            if rc == -9 and tail[-1:] != ["Timeout"] and not is_cancelled(asset_id):
                return False, f"{cmd[0]} was killed, possibly because memory ran out"
            return False, tail[-1] if tail else f"{cmd[0]} failed"
        destination = cmd[2]
        if not os.path.isfile(destination) or os.path.getsize(destination) == 0:
            return False, f"{cmd[0]} produced no output"
    return True, ""


def _image_skip_reason(src_fmt: str, params: dict) -> tuple[str, str]:
    if params.get("download_only"):
        return "", ""
    fmt = src_fmt.lower()
    photo_format = params.get("photo_format", "jpeg")
    if photo_format not in ("jpeg", "jxl"):
        return "Unsupported photo output format", "bad format"
    if photo_format == "jxl" and not (shutil.which("cjxl") and shutil.which("djxl")):
        return "JPEG XL requires cjxl and djxl (install libjxl-tools)", "no cjxl"
    if fmt in RAW_PHOTO_EXTS and not params.get("compress_raw", False):
        return f"{src_fmt}: RAW is not compressed (enable it in settings)", "RAW off"
    if photo_convert.needs_pixel_path(fmt, None, params.get("photo_max_mp")):
        if not photo_convert.decoder_for(fmt):
            return f"{src_fmt}: no decoder for this format", "no decoder"
        if not shutil.which("exiftool"):
            return ("Converting photos requires exiftool (install libimage-exiftool-perl)",
                    "no exiftool")
    return "", ""


def _encode_photo(asset_id, params, fmt, src, out_path, old_size, pixel_path, has_clip):
    """Encode one still to out_path, through a decoded PNG when `pixel_path` is set,
    and log any failure on the job. Returns (ok, JPEG quality label or None)."""
    is_jxl = params.get("photo_format", "jpeg") == "jxl"
    preview = params.get("confirm", True) or not params.get("replace", True)
    ok, used_q, encode_src = True, None, src
    decoded_path = os.path.join(WORK_DIR, f"{asset_id}_decoded.png")
    if pixel_path:
        encode_src = decoded_path
        ok, err = photo_convert.decode_to_png(src, fmt, decoded_path,
                                              params.get("photo_max_mp") or None, asset_id)
        if ok and not is_jxl and photo_convert.has_transparency(decoded_path, asset_id):
            ok, err = False, "JPEG cannot keep the transparency of this photo"
        if not ok:
            update_job(asset_id, log=f"Decode: {err}")
    if ok and is_jxl:
        ok, err = _encode_jxl_image(
            encode_src, out_path, asset_id, params.get("threads"), preview=preview,
            distance=params.get("photo_jxl_distance", 0),
            effort=params.get("photo_jxl_effort", 7), pixels=pixel_path)
        if not ok:
            update_job(asset_id, log=f"JPEG XL: {err}")
    elif ok:
        # Probe the original: the decoded PNG is RGB and would always read as 4:4:4.
        pix_fmt = jpeg_pix_fmt(src, params.get("photo_jpeg_chroma", "source"), asset_id)
        ok, used_q, _ = compress_image_to_target(
            encode_src, out_path, old_size, params.get("photo_target_savings", 40),
            asset_id, pix_fmt)
    if ok and pixel_path:
        ok, err = photo_convert.copy_metadata(src, out_path, asset_id)
        if not ok:
            update_job(asset_id, log=f"Metadata: {err}")
    # The other outputs come straight from a JPEG that is known to have no motion tags.
    if ok and (pixel_path or has_clip) and photo_convert.motion_trailer(out_path, asset_id, quick=False) != 0:
        ok = False
        update_job(asset_id, log="Motion tags remain in the new file")
    cleanup_temp(decoded_path)
    return ok, used_q


def _recompress_linked_video(env, asset_id, video_id, params, out_path, backup_dir):
    """Re-encode a still's linked motion video and check it against Min. Savings.

    Returns (out_path, backup_path, old_size, new_size, note). When the video is
    kept, its files are gone, the first two and new_size are None and note says why."""
    detail = params["_motion_detail"]
    name = detail.get("originalFileName") or f"{video_id}.mov"
    old_size, new_size, note = _asset_size(detail), None, None
    ok, log, backup_path = _encode_motion_video(
        env, asset_id, video_id, name, old_size, params, out_path,
        os.path.join(backup_dir, secure_filename(f"{asset_id}_motion_{name}"))
        if params.get("replace", True) else None)
    if ok:
        new_size = os.path.getsize(out_path)
        saved = old_size - new_size
        pct = (saved / old_size * 100.0) if old_size else 0.0
        min_savings = params.get("min_savings", 10)
        if saved <= 0 or pct < float(min_savings):
            note = f"Motion video kept, not smaller: {savings_shortfall(saved, pct, min_savings)[0]}"
    else:
        note = f"Motion video kept: {log}"
    if note:
        cleanup_temp(out_path, backup_path)
        out_path, backup_path, new_size = None, None, None
    update_job(asset_id, video_old_size=old_size, video_new_size=new_size,
               _video_note=note, _video_name=name)
    return out_path, backup_path, old_size, new_size, note


def process_image_job(env, asset_id, params):
    """Download, recompress to JPEG or JPEG XL, and optionally replace."""
    name = params.get("name") or asset_id
    download_only = params.get("download_only", False)
    replace = params.get("replace", True)
    confirm = params.get("confirm", True)
    backup_dir = params.get("backup_dir") or BACKUP_DIR
    target_savings = params.get("photo_target_savings", 40)
    photo_format = params.get("photo_format", "jpeg")
    jxl_distance = params.get("photo_jxl_distance", 0)
    jxl_effort = params.get("photo_jxl_effort", 7)
    is_jxl = photo_format == "jxl"
    output_ext = ".jxl" if is_jxl else ".jpg"
    output_mime = "image/jxl" if is_jxl else "image/jpeg"
    output_codec = "JPEG XL" if is_jxl else "JPEG"

    os.makedirs(WORK_DIR, exist_ok=True)
    os.makedirs(backup_dir, exist_ok=True)

    ext = os.path.splitext(name)[1] or ".jpg"
    src_fmt = (os.path.splitext(name)[1].lstrip(".") or "img").upper()
    src_path = os.path.join(WORK_DIR, f"{asset_id}_src{ext}")
    out_path = os.path.join(WORK_DIR, f"{asset_id}_out{output_ext}")

    fmt = src_fmt.lower()
    max_mp = params.get("photo_max_mp") or None
    # Format conversions need the output extension in the uploaded filename.
    upload_name = (os.path.splitext(name)[0] + output_ext
                   if is_jxl or fmt not in JPEG_PHOTO_EXTS else name)

    skip_msg, skip_reason = _image_skip_reason(src_fmt, params)
    if skip_msg:
        update_job(
            asset_id,
            status="skipped",
            codec=src_fmt,
            log=skip_msg,
            skip_reason=skip_reason,
        )
        emit_job_update(asset_id)
        append_csv_log(
            [utcnow_iso(), asset_id, name, src_fmt, None, None, None, "skipped"]
        )
        broadcast_queue_update()
        return

    job_size = params.get("size") or 0
    ok_space, need = has_free_space(job_size)
    if job_size and not ok_space and not params.get("_admitted"):
        free = shutil.disk_usage(WORK_DIR).free
        update_job(asset_id, status="error",
                   log=f"Not enough disk space: {human_size(free)} free, ~{human_size(need)} needed")
        emit_job_update(asset_id)
        append_csv_log([utcnow_iso(), asset_id, name, src_fmt, None, None, None, "error"])
        broadcast_queue_update()
        return

    update_job(asset_id, status="downloading", started_at=utcnow_iso(),
               codec=src_fmt, log="Downloading original")
    emit_job_update(asset_id)

    ok, reason = _download_for_job(env, asset_id, asset_id, src_path, job_size)
    if not ok:
        cancelled = reason == "cancelled"
        update_job(asset_id, status="cancelled" if cancelled else "error",
                   log="Cancelled" if cancelled else f"Download failed: {reason}")
        emit_job_update(asset_id)
        append_csv_log([utcnow_iso(), asset_id, name, "", None, None, None,
                        "cancelled" if cancelled else "error"])
        cleanup_temp(src_path)
        return

    old_size = os.path.getsize(src_path) if os.path.isfile(src_path) else 0
    update_job(asset_id, old_size=old_size)

    if download_only:
        update_job(asset_id, status="downloaded", progress=100.0,
                   log=f"Downloaded to {src_path}")
        emit_job_update(asset_id)
        append_csv_log([utcnow_iso(), asset_id, name, src_fmt,
                        old_size, None, None, "downloaded"])
        return

    def stop_downloaded(status, log, reason=None):
        # A probe killed by Cancel looks like an unreadable file, so check that first.
        if is_cancelled(asset_id):
            status, log, reason = "cancelled", "Cancelled", None
        update_job(asset_id, status=status, log=log, skip_reason=reason)
        emit_job_update(asset_id)
        append_csv_log([utcnow_iso(), asset_id, name, src_fmt, old_size, None, None, status])
        broadcast_queue_update()
        cleanup_temp(src_path)

    real_fmt = photo_convert.real_format(src_path, fmt)
    if not real_fmt:
        return stop_downloaded("skipped", f"This {src_fmt} file does not contain a supported "
                               "photo format", "unsupported contents")
    if real_fmt != fmt:
        # Named like one format, but it is another: treat it as what it is.
        fmt, src_fmt = real_fmt, real_fmt.upper()
        update_job(asset_id, codec=src_fmt)
        skip_msg, skip_reason = _image_skip_reason(src_fmt, params)
        if skip_msg:
            return stop_downloaded("skipped", skip_msg, skip_reason)

    pixel_path = photo_convert.needs_pixel_path(fmt, None, max_mp)
    if pixel_path and fmt in JPEG_PHOTO_EXTS:
        width, height, _ = probe_image(src_path, asset_id)
        pixel_path = photo_convert.needs_pixel_path(
            fmt, width * height / 1e6 if width and height else None, max_mp)
    update_job(asset_id, pixel_path=pixel_path)

    # No tool here carries a gain map into the output, so converting would lose the HDR.
    gain_map = photo_convert.has_gain_map(src_path, fmt, asset_id)
    if gain_map is None:
        return stop_downloaded("skipped", "Could not check this photo for a gain map", "unreadable")
    if gain_map:
        return stop_downloaded("skipped", "Ultra HDR photo (gain map) skipped: converting would "
                               "lose the HDR", "Ultra HDR")
    if pixel_path:
        skip_msg, skip_reason = photo_convert.still_problem(src_path, fmt, asset_id)
        if skip_msg:
            return stop_downloaded("skipped", skip_msg, skip_reason)

    # A motion photo carries its clip after the JPEG. Immich keeps its own copy
    # as the linked video, so encode the still alone; the backup keeps the clip.
    video_id = (params.get("_source_detail") or {}).get("livePhotoVideoId")
    keep_motion = params.get("motion_action", "remove") != "remove"
    clip = photo_convert.motion_trailer(src_path, asset_id, quick=fmt in JPEG_PHOTO_EXTS)
    if clip is None:
        return stop_downloaded("skipped", "Could not confirm where the embedded motion clip starts",
                               "unknown motion layout")
    if clip and not video_id and keep_motion:
        return stop_downloaded("skipped", "Immich has not extracted the embedded motion clip, so "
                               "replacing the photo would lose it", "motion not extracted")
    still_path = src_path
    if clip:
        still_path = os.path.join(WORK_DIR, f"{asset_id}_still{ext}")
        ok, err = photo_convert.strip_motion(src_path, still_path, clip, asset_id)
        if not ok:
            cleanup_temp(still_path)
            return stop_downloaded("error", f"Motion clip: {err}")
        # Savings count against the still: the clip already lives on as Immich's video.
        old_size = os.path.getsize(still_path)
        update_job(asset_id, old_size=old_size)
    motion_note = None
    if video_id:
        motion_note = ("Motion video kept (relinked)" if keep_motion
                       else "Motion video removed (setting: Remove)")
    elif clip:
        motion_note = "Embedded motion clip removed (setting: Remove)"
    # The replacement stops if the link is no longer this one, None included.
    update_job(asset_id, motion_note=motion_note, _video_id=video_id)
    jxl_setting = (f"lossy, distance {jxl_distance}" if jxl_distance > 0
                   else "lossless" if pixel_path
                   else "lossless JPEG reconstruction") + f", effort {jxl_effort}"
    update_job(asset_id, status="encoding", progress=0.0,
               log=(f"Compressing photo to JPEG XL ({jxl_setting})" if is_jxl else
                    f"Compressing photo (target ~{float(target_savings):.0f}%)"))
    emit_job_update(asset_id)

    ok, used_q = _encode_photo(asset_id, params, fmt, still_path, out_path, old_size, pixel_path,
                               has_clip=bool(clip))
    used_q = used_q or jxl_setting
    if still_path != src_path:
        cleanup_temp(still_path)
    if not ok or not os.path.isfile(out_path) or is_cancelled(asset_id):
        cancelled = is_cancelled(asset_id)
        # Keep the encoder's error message unless the user cancelled.
        update_job(asset_id, status="cancelled" if cancelled else "error",
                   **({"log": "Cancelled"} if cancelled else {}))
        emit_job_update(asset_id)
        append_csv_log([utcnow_iso(), asset_id, name, src_fmt, old_size, None,
                        None, "cancelled" if cancelled else "error"])
        cleanup_temp(src_path)
        cleanup_encoded_file(out_path)
        return

    new_size = os.path.getsize(out_path)
    savings = old_size - new_size
    savings_pct = (savings / old_size * 100.0) if old_size else 0.0
    min_savings = params.get("min_savings", 10)
    still_ok = savings > 0 and savings_pct >= float(min_savings)

    # With Recompress, the linked motion video is re-encoded too. Each part is
    # checked on its own, so a video that grows never rides along with the still.
    motion_out, video_backup, video_old, video_new, video_note = None, None, 0, None, None
    if video_id and params.get("motion_action") == "recompress" and params.get("_motion_detail"):
        motion_out, video_backup, video_old, video_new, video_note = _recompress_linked_video(
            env, asset_id, video_id, params,
            os.path.join(WORK_DIR, f"{asset_id}_motion_out.mp4"), backup_dir)
        if is_cancelled(asset_id):
            update_job(asset_id, status="cancelled", log="Cancelled")
            emit_job_update(asset_id)
            append_csv_log([utcnow_iso(), asset_id, name, src_fmt, old_size, None, None,
                            "cancelled"])
            cleanup_temp(src_path, motion_out, video_backup)
            cleanup_encoded_file(out_path)
            return
        motion_note = video_note or motion_note

    if not still_ok and not motion_out:
        log, skip_reason = savings_shortfall(savings, savings_pct, min_savings)
        if video_note:
            log = f"Photo: {log}. {video_note}"
        update_job(asset_id, status="skipped", new_size=new_size,
                   savings=max(savings, 0), savings_human=human_size(max(savings, 0)),
                   log=log, skip_reason=skip_reason)
        emit_job_update(asset_id)
        append_csv_log([utcnow_iso(), asset_id, name, src_fmt,
                        old_size, new_size, savings, "skipped"])
        cleanup_temp(src_path)
        cleanup_encoded_file(out_path)
        return

    still_kept = not still_ok
    if still_kept:
        # Only the video is replaced, the way the Live Photos tab does it.
        cleanup_encoded_file(out_path)
        out_path = None
        motion_note = "Photo kept, not smaller; motion video recompressed"
    total = (0 if still_kept else savings) + ((video_old - video_new) if motion_out else 0)
    update_job(asset_id, status="encoded", progress=100.0, new_size=new_size,
               savings=total, savings_human=human_size(total),
               new_codec=output_codec, _output_mime=output_mime,
               _upload_name=upload_name, still_kept=still_kept, motion_note=motion_note,
               _motion_out_path=motion_out,
               log=(f"Compressed: {savings_pct:.0f}% saved ({used_q})" if is_jxl else
                    f"Compressed: {savings_pct:.0f}% saved (target ~{float(target_savings):.0f}%, {used_q})")
               + (f". {motion_note}" if motion_note else ""))
    emit_job_update(asset_id)

    if not replace:
        update_job(asset_id, status="encoded", _out_path=out_path,
                   log=f"Compressed, saved to {out_path or motion_out}")
        emit_job_update(asset_id)
        append_csv_log([utcnow_iso(), asset_id, name, src_fmt,
                        old_size, new_size, total, "encoded"])
        cleanup_temp(src_path)
        return

    if still_kept:
        cleanup_temp(src_path)
        record_backup(asset_id, video_backup)
    else:
        # secure_filename keeps the original name readable while stripping path
        # separators and ".." so a crafted asset name cannot escape backup_dir.
        backup_path = os.path.join(backup_dir, secure_filename(f"{asset_id}_{name}"))
        try:
            shutil.copy2(src_path, backup_path)
        except OSError:
            cleanup_temp(backup_path)
            backup_path = None
        cleanup_temp(src_path)
        record_backup(asset_id, backup_path)
        update_job(asset_id, _motion_backup_path=video_backup)

    if confirm:
        update_job(asset_id, status="review", _out_path=out_path,
                   _upload_name=upload_name,
                   log="Ready for confirmation – review the result and approve")
        emit_job_update(asset_id)
        return

    do_replace(env, asset_id, upload_name, out_path, old_size, new_size,
               savings, src_fmt, mime=output_mime, tag_name=params.get("tag_name", ""))


def _encode_motion_video(env, asset_id, video_id, video_name, video_size, params, out_path,
                        backup_path):
    """Download a Live Photo's video, copy it to `backup_path` (None skips the
    backup) and re-encode it with the Video settings. On failure every file it
    wrote is removed. Returns (ok, error_log, backup_path)."""
    vext = os.path.splitext(video_name)[1] or ".mov"
    src_path = os.path.join(WORK_DIR, f"{asset_id}_motion_src{vext}")
    update_job(asset_id, log="Downloading motion video…")
    emit_job_update(asset_id)
    ok, reason = _download_for_job(env, asset_id, video_id, src_path, video_size,
                                   label="Downloading motion video")
    if not ok:
        cleanup_temp(src_path)
        return False, ("Cancelled" if reason == "cancelled"
                       else f"Motion video download failed: {reason}"), None
    if backup_path:
        try:
            shutil.copy2(src_path, backup_path)
        except OSError:
            cleanup_temp(backup_path)
            backup_path = None
    _, src_duration = ffprobe_info(src_path)
    # Nothing to kill yet: a cancel during the backup or probe is only seen here.
    if is_cancelled(asset_id):
        cleanup_temp(src_path, backup_path)
        return False, "Cancelled", None
    update_job(asset_id, status="encoding", progress=0.0, log="Compressing motion video")
    emit_job_update(asset_id)
    cmd = build_handbrake_cmd(src_path, out_path, params.get("encoder", "x265"),
                              params.get("quality", 24), params.get("preset", "medium"),
                              params.get("resolution", "original"), params.get("threads"))
    ok = run_handbrake(cmd, asset_id, src_duration)
    cancelled = is_cancelled(asset_id)
    cleanup_temp(src_path)
    if cancelled or not ok or not os.path.isfile(out_path):
        cleanup_temp(out_path, backup_path)
        return False, "Cancelled" if cancelled else "HandBrake error", None
    return True, "", backup_path


def _end_motion_job(asset_id, name, video_size, status, log, *temp_paths):
    """Stop a Live Photo job before review or replacement and delete its temp files."""
    update_job(asset_id, status=status, log=log)
    emit_job_update(asset_id)
    append_csv_log([utcnow_iso(), asset_id, name, "MOTION", video_size, None, None, status])
    cleanup_temp(*temp_paths)


def _stop_motion_download(asset_id, name, video_size, reason, dest):
    cancelled = reason == "cancelled"
    _end_motion_job(asset_id, name, video_size, "cancelled" if cancelled else "error",
                    "Cancelled" if cancelled else f"Motion video download failed: {reason}",
                    dest)


def process_motionphoto_job(env, asset_id, params):
    """Act on a Live/motion photo's video. The job's asset_id is the still IMAGE;
    the motion video is its linked (hidden) VIDEO asset. The action is set by
    `motion_action`: 'remove' (strip), 'recompress' (re-encode + relink), or
    'keep' (analyze only). The still photo is never modified."""
    name = params.get("name") or asset_id
    motion_action = params.get("motion_action", "remove")
    download_only = params.get("download_only", False)
    replace = params.get("replace", True)
    confirm = params.get("confirm", True)
    backup_dir = params.get("backup_dir") or BACKUP_DIR
    os.makedirs(WORK_DIR, exist_ok=True)
    os.makedirs(backup_dir, exist_ok=True)

    update_job(asset_id, status="downloading", started_at=utcnow_iso(),
               codec="MOTION", log="Searching for motion video…")
    emit_job_update(asset_id)

    detail = params.get("_source_detail") or fetch_asset(env, asset_id)
    video_id = detail.get("livePhotoVideoId")
    if not video_id:
        update_job(asset_id, status="skipped", skip_reason="no motion",
                   log="No motion video (livePhotoVideoId empty)")
        emit_job_update(asset_id)
        append_csv_log([utcnow_iso(), asset_id, name, "MOTION", None, None, None, "skipped"])
        broadcast_queue_update()
        return

    vdetail = params.get("_motion_detail") or fetch_asset(env, video_id)
    vinfo = vdetail.get("exifInfo") or {}
    try:
        video_size = int(vinfo.get("fileSizeInByte") or vdetail.get("fileSizeInByte") or 0)
    except (TypeError, ValueError):
        video_size = 0
    video_name = vdetail.get("originalFileName") or f"{video_id}.mov"
    update_job(asset_id, old_size=video_size)

    if download_only:
        ext = os.path.splitext(video_name)[1] or ".mov"
        dest = os.path.join(WORK_DIR, f"{asset_id}_motion{ext}")
        ok, reason = _download_for_job(env, asset_id, video_id, dest, video_size,
                                       label="Downloading motion video")
        if not ok:
            _stop_motion_download(asset_id, name, video_size, reason, dest)
            return
        update_job(asset_id, status="downloaded", progress=100.0,
                   log=f"Motion video downloaded: {dest}")
        emit_job_update(asset_id)
        append_csv_log([utcnow_iso(), asset_id, name, "MOTION", video_size, None, None, "downloaded"])
        return

    # 'keep' → report only, never touch the asset.
    if motion_action == "keep":
        update_job(asset_id, status="skipped", new_size=video_size, savings=0,
                   skip_reason="kept",
                   log=f"Live Photo kept – motion video ({human_size(video_size)}) unchanged")
        emit_job_update(asset_id)
        append_csv_log([utcnow_iso(), asset_id, name, "MOTION", video_size, video_size, 0, "skipped"])
        broadcast_queue_update()
        return

    if motion_action == "recompress":
        out_path = os.path.join(WORK_DIR, f"{asset_id}_out.mp4")
        ok, log, backup_path = _encode_motion_video(
            env, asset_id, video_id, video_name, video_size, params, out_path,
            os.path.join(backup_dir, f"{video_id}_{video_name}"))
        if not ok:
            _end_motion_job(asset_id, name, video_size,
                            "cancelled" if is_cancelled(asset_id) else "error", log)
            return

        new_size = os.path.getsize(out_path)
        savings = video_size - new_size
        savings_pct = (savings / video_size * 100.0) if video_size else 0.0
        min_savings = params.get("min_savings", 10)
        if savings_pct < float(min_savings):
            log, skip_reason = savings_shortfall(savings, savings_pct, min_savings)
            update_job(asset_id, status="skipped", new_size=new_size,
                       savings=max(savings, 0), savings_human=human_size(max(savings, 0)),
                       log=log, skip_reason=skip_reason)
            emit_job_update(asset_id)
            append_csv_log([utcnow_iso(), asset_id, name, "MOTION", video_size, new_size, savings, "skipped"])
            cleanup_temp(out_path, backup_path)
            return

        update_job(asset_id, status="encoded", progress=100.0, new_size=new_size,
                   savings=savings, savings_human=human_size(savings), new_codec="HEVC",
                   log=f"Compressed: {savings_pct:.0f}% saved")
        emit_job_update(asset_id)

        if not replace:
            update_job(asset_id, status="encoded", _out_path=out_path,
                       log=f"Compressed, saved to {out_path}")
            emit_job_update(asset_id)
            append_csv_log([utcnow_iso(), asset_id, name, "MOTION", video_size, new_size, savings, "encoded"])
            cleanup_temp(backup_path)
            return

        record_backup(asset_id, backup_path)
        if confirm:
            update_job(asset_id, status="review", _out_path=out_path, _video_id=video_id,
                       _video_name=video_name,
                       log="Ready for confirmation – review the result and approve")
            emit_job_update(asset_id)
            return

        do_recompress_motion(env, asset_id, video_id, out_path, video_name,
                             video_size, new_size, savings)
        return

    # 'remove' (strip) — back up the motion video locally, then unlink + trash it.
    backup_path = None
    if replace:
        backup_path = os.path.join(backup_dir, f"{video_id}_{video_name}")
        ok, reason = _download_for_job(env, asset_id, video_id, backup_path, video_size,
                                       label="Downloading motion video backup")
        if reason == "cancelled" or is_cancelled(asset_id):
            _end_motion_job(asset_id, name, video_size, "cancelled", "Cancelled", backup_path)
            return
        if not ok:
            # Keep going without a backup, as the other media paths do, but drop
            # the partial file so it is not mistaken for one.
            cleanup_temp(backup_path)
            backup_path = None

    update_job(asset_id, status="encoded", progress=100.0, new_size=0,
               savings=video_size, savings_human=human_size(video_size),
               new_codec="—",
               log=f"Motion video found ({human_size(video_size)})")
    emit_job_update(asset_id)

    if not replace:
        update_job(asset_id, status="encoded",
                   log="Analyzed – motion video not removed")
        emit_job_update(asset_id)
        append_csv_log([utcnow_iso(), asset_id, name, "MOTION", video_size, 0, video_size, "encoded"])
        return

    if is_cancelled(asset_id):
        _end_motion_job(asset_id, name, video_size, "cancelled", "Cancelled", backup_path)
        return
    record_backup(asset_id, backup_path)
    if confirm:
        update_job(asset_id, status="review", _video_id=video_id,
                   _video_name=video_name,
                   log="Ready – motion video will be removed (photo is preserved)")
        emit_job_update(asset_id)
        return

    do_strip_motion(env, asset_id, video_id, name, video_size)


def process_job(asset_id: str, env: Optional[dict] = None) -> None:
    _env = get_env()
    with _state_lock:
        job = _jobs.get(asset_id)
        if not job:
            return
        if job.get("_cancel"):
            job["status"] = "cancelled"
        params = dict(job)
    if params.get("_cancel"):
        emit_job_update(asset_id)
        return

    # Use the key that actually owns this asset, not just the one captured at
    # enqueue (which can be wrong/stale in multi-user setups → Immich 400).
    if env is None:
        env = env_for_asset_verified(_env, asset_id, params.get("_key_idx", 0))
    with _asset_key_lock:
        resolved_idx = _asset_key_map.get(asset_id, params.get("_key_idx", 0))
    # Persist the corrected key on the job so the confirm/replace path uses it too.
    params["_key_idx"] = resolved_idx
    update_job(asset_id, _key_idx=resolved_idx)

    if params.get("media") == "image":
        process_image_job(env, asset_id, params)
        return

    if params.get("media") == "motionphoto":
        process_motionphoto_job(env, asset_id, params)
        return

    name = params.get("name") or asset_id
    skip_codecs = [c.strip().lower() for c in str(params.get("skip_codecs", "")).split(",") if c.strip()]
    download_only = params.get("download_only", False)
    replace = params.get("replace", True)
    backup_dir = params.get("backup_dir") or BACKUP_DIR

    os.makedirs(WORK_DIR, exist_ok=True)
    os.makedirs(backup_dir, exist_ok=True)

    ext = os.path.splitext(name)[1] or ".bin"
    src_path = os.path.join(WORK_DIR, f"{asset_id}_src{ext}")
    out_path = os.path.join(WORK_DIR, f"{asset_id}_out.mp4")

    job_size = params.get("size") or 0
    if skip_codecs and not download_only and not params.get("_codec_checked"):
        # Probe the original over HTTP first so a skipped video is never
        # downloaded. If the probe fails, the check after the download decides.
        update_job(asset_id, status="downloading", started_at=utcnow_iso(),
                   log="Checking source codec")
        emit_job_update(asset_id)
        remote_codec = probe_original_codec(env, asset_id)
        # A cancel during the probe is left to download_original to report.
        if not is_cancelled(asset_id) and skip_listed_codec(
                asset_id, name, remote_codec, skip_codecs, job_size or None):
            return

    ok_space, need = has_free_space(job_size)
    if job_size and not ok_space and not params.get("_admitted"):
        free = shutil.disk_usage(WORK_DIR).free
        update_job(asset_id, status="error",
                   log=f"Not enough disk space: {human_size(free)} free, ~{human_size(need)} needed")
        emit_job_update(asset_id)
        append_csv_log([utcnow_iso(), asset_id, name, "", None, None, None, "error"])
        broadcast_queue_update()
        return

    update_job(asset_id, status="downloading", started_at=utcnow_iso(),
               log="Downloading original")
    emit_job_update(asset_id)

    ok, reason = _download_for_job(env, asset_id, asset_id, src_path, job_size)
    if not ok:
        cancelled = reason == "cancelled"
        update_job(asset_id, status="cancelled" if cancelled else "error",
                   log="Cancelled" if cancelled else f"Download failed: {reason}")
        emit_job_update(asset_id)
        append_csv_log([utcnow_iso(), asset_id, name, "", None, None, None,
                        "cancelled" if cancelled else "error"])
        cleanup_temp(src_path)
        return

    old_size = os.path.getsize(src_path) if os.path.isfile(src_path) else 0
    src_codec, src_duration = ffprobe_info(src_path)
    update_job(asset_id, old_size=old_size, codec=src_codec)

    if download_only:
        update_job(asset_id, status="downloaded", progress=100.0,
                   log=f"Downloaded to {src_path}")
        emit_job_update(asset_id)
        append_csv_log([utcnow_iso(), asset_id, name, src_codec or "",
                        old_size, None, None, "downloaded"])
        return

    if skip_listed_codec(asset_id, name, src_codec, skip_codecs, old_size):
        cleanup_temp(src_path)
        return

    update_job(asset_id, status="encoding", progress=0.0, log="Encoding")
    emit_job_update(asset_id)

    cmd = build_handbrake_cmd(src_path, out_path, params.get("encoder", "x265"),
                              params.get("quality", 24), params.get("preset", "medium"),
                              params.get("resolution", "original"), params.get("threads"))
    ok = run_handbrake(cmd, asset_id, src_duration)
    if not ok or not os.path.isfile(out_path):
        cancelled = is_cancelled(asset_id)
        update_job(asset_id, status="cancelled" if cancelled else "error",
                   log="Cancelled" if cancelled else "HandBrake error")
        emit_job_update(asset_id)
        append_csv_log([utcnow_iso(), asset_id, name, src_codec or "",
                        old_size, None, None, "cancelled" if cancelled else "error"])
        cleanup_temp(src_path, out_path)
        return

    out_codec, out_duration = ffprobe_info(out_path)
    if (src_duration is not None and out_duration is not None
            and abs(src_duration - out_duration) > 2.0):
        update_job(asset_id, status="error",
                   log=f"Duration deviation {abs(src_duration - out_duration):.1f}s")
        emit_job_update(asset_id)
        append_csv_log([utcnow_iso(), asset_id, name, src_codec or "",
                        old_size, None, None, "error"])
        cleanup_temp(src_path, out_path)
        return

    new_size = os.path.getsize(out_path)
    savings = old_size - new_size
    savings_pct = (savings / old_size * 100.0) if old_size else 0.0
    min_savings = params.get("min_savings", 10)

    if savings_pct < float(min_savings):
        log, skip_reason = savings_shortfall(savings, savings_pct, min_savings)
        update_job(asset_id, status="skipped", new_size=new_size,
                   savings=max(savings, 0), savings_human=human_size(max(savings, 0)),
                   log=log, skip_reason=skip_reason)
        emit_job_update(asset_id)
        append_csv_log([utcnow_iso(), asset_id, name, src_codec or "",
                        old_size, new_size, savings, "skipped"])
        cleanup_temp(src_path, out_path)
        return

    confirm = params.get("confirm", True)

    update_job(asset_id, status="encoded", progress=100.0, new_size=new_size,
               savings=savings, savings_human=human_size(savings),
               new_codec=out_codec, log="Encoded")
    emit_job_update(asset_id)

    if not replace:
        update_job(asset_id, status="encoded", _out_path=out_path,
                   log=f"Encoded, kept at {out_path}")
        emit_job_update(asset_id)
        append_csv_log([utcnow_iso(), asset_id, name, src_codec or "",
                        old_size, new_size, savings, "encoded"])
        cleanup_temp(src_path)
        return

    # secure_filename keeps the original name readable while stripping path
    # separators and ".." so a crafted asset name cannot escape backup_dir.
    backup_path = os.path.join(backup_dir, secure_filename(f"{asset_id}_{name}"))
    try:
        shutil.copy2(src_path, backup_path)
    except OSError:
        cleanup_temp(backup_path)
        backup_path = None
    cleanup_temp(src_path)
    record_backup(asset_id, backup_path)

    if confirm:
        update_job(asset_id, status="review", _out_path=out_path,
                   log="Ready for confirmation – review the result and approve")
        emit_job_update(asset_id)
        return

    do_replace(env, asset_id, name, out_path, old_size, new_size,
               savings, src_codec, tag_name=params.get("tag_name", ""))


def _non_negative_int(value: object) -> int:
    try:
        return max(0, int(value or 0))
    except (ValueError, TypeError, OverflowError):
        return 0


def _asset_size(detail: dict) -> int:
    return _non_negative_int(
        (detail.get("exifInfo") or {}).get("fileSizeInByte")
        or detail.get("fileSizeInByte")
    )


def _pixels(detail: dict) -> int:
    exif = detail.get("exifInfo") or {}
    return _non_negative_int(
        exif.get("exifImageWidth") or exif.get("imageWidth")
    ) * _non_negative_int(exif.get("exifImageHeight") or exif.get("imageHeight"))


def _jxl_scratch_size(params: dict, detail: dict, size: int) -> int:
    """JPEG XL output kept for review or download is decoded for a preview."""
    if params.get("photo_format") != "jxl" or not (
        params.get("confirm", True) or not params.get("replace", True)
    ):
        return 0
    return max(size, _pixels(detail) * 8 + 1024**2)  # up to 16-bit RGBA


def _png_scratch_size(params: dict, detail: dict, size: int) -> int:
    """The decoded PNG of a conversion, at most 16-bit RGB. RAW and JPEG XL
    decoders write their own copy first."""
    fmt = os.path.splitext(params.get("name") or "")[1].lstrip(".")
    pixels = _pixels(detail)
    if not photo_convert.needs_pixel_path(
            fmt, pixels / 1e6 if pixels else None, params.get("photo_max_mp")):
        return 0
    # shortcut: without dimensions, assume 30x the file; a flat PNG can decode larger.
    decoded = pixels * 6 if pixels else size * 30
    return decoded * (1 if photo_convert.decoder_for(fmt) == "ffmpeg" else 2)


def _disk_needs(
    asset_id: str, params: dict, detail: dict, size: int, backup_dir: str,
    motion_size: int = 0,
) -> tuple[scheduler.DiskNeed, ...]:
    """What a job may still write. Work files are named after the job id; a
    Live Photo's motion backup is named after its linked video id."""
    work_prefix = f"{asset_id}_"
    if params.get("download_only"):
        return (scheduler.DiskNeed(WORK_DIR, size, work_prefix),)
    replace = params.get("replace", True)
    if params.get("media") == "motionphoto":
        video_id = detail.get("livePhotoVideoId")
        action = params.get("motion_action")
        if not video_id or action == "keep":
            return ()
        backup = (
            (scheduler.DiskNeed(backup_dir, size, f"{video_id}_"),) if replace else ()
        )
        if action == "remove":
            return backup
        return (scheduler.DiskNeed(WORK_DIR, size * 2, work_prefix),) + backup
    work_size = size * 2
    if params.get("media") == "image":
        # JPEG quality search briefly keeps a probe as well as the final output.
        work_size += (size + _jxl_scratch_size(params, detail, size)
                      + _png_scratch_size(params, detail, size))
        name_ext = os.path.splitext(params.get("name") or "")[1].lstrip(".").lower()
        if name_ext in JPEG_PHOTO_EXTS:
            work_size += size  # a motion photo's still, cut from its clip
        # With Recompress, the linked video is downloaded, encoded and backed up too.
        work_size += motion_size * 2
    backup_size = size + (motion_size if params.get("media") == "image" else 0)
    backup = (scheduler.DiskNeed(backup_dir, backup_size, work_prefix),) if replace else ()
    return (scheduler.DiskNeed(WORK_DIR, work_size, work_prefix),) + backup


def _prepare_job(asset_id: str) -> scheduler.PreparedWork:
    with _state_lock:
        params = dict(_jobs[asset_id])
    if params.get("_cancel"):
        return scheduler.PreparedWork(run=lambda: False)
    env = env_for_asset_verified(get_env(), asset_id, params.get("_key_idx", 0))
    with _asset_key_lock:
        resolved_idx = _asset_key_map.get(asset_id, params.get("_key_idx", 0))
    detail = fetch_asset(env, asset_id)
    if detail.get("isTrashed"):
        raise RuntimeError("Original asset is in the Immich trash. Refresh the selection.")
    assets = {asset_id}
    motion = {}
    size = _asset_size(detail) or _non_negative_int(params.get("size"))
    if params.get("media") == "motionphoto":
        video_id = detail.get("livePhotoVideoId")
        if video_id:
            assets.add(video_id)
            motion = fetch_asset(env, video_id)
            if motion.get("isTrashed"):
                raise RuntimeError("Motion video is in the Immich trash. Refresh the selection.")
            size = _asset_size(motion)
        else:
            size = 0
        if params.get("motion_action") == "keep" and not params.get("download_only"):
            size = 0
    if params.get("media") == "image":
        name = params.get("name") or asset_id
        fmt = (os.path.splitext(name)[1].lstrip(".") or "img").upper()
        if _image_skip_reason(fmt, params)[0]:

            def skip_image() -> scheduler.KeepClaims:
                process_job(asset_id, env)
                return False

            return scheduler.PreparedWork(run=skip_image, assets=frozenset(assets))
        video_id = detail.get("livePhotoVideoId")
        if video_id and not params.get("download_only"):
            # Replacing the still relinks, re-encodes or trashes its clip, so own it too.
            assets.add(video_id)
        if (video_id and params.get("motion_action") == "recompress"
                and not params.get("download_only")):
            motion = fetch_asset(env, video_id)
            if motion.get("isTrashed"):
                raise RuntimeError("Motion video is in the Immich trash. Refresh the selection.")
    elif params.get("media") != "motionphoto" and not params.get("download_only"):
        skip_codecs = [
            codec.strip().lower()
            for codec in str(params.get("skip_codecs", "")).split(",")
            if codec.strip()
        ]
        if skip_codecs:
            codec = probe_original_codec(env, asset_id)
            if not is_cancelled(asset_id) and skip_listed_codec(
                asset_id, params.get("name") or asset_id, codec, skip_codecs, size
            ):
                return scheduler.PreparedWork(run=lambda: False)
            update_job(asset_id, _codec_checked=True)
    os.makedirs(WORK_DIR, exist_ok=True)
    backup_dir = params.get("backup_dir") or BACKUP_DIR
    os.makedirs(backup_dir, exist_ok=True)
    disk = _disk_needs(asset_id, params, detail, size, backup_dir,
                       _asset_size(motion) if params.get("media") == "image" else 0)
    update_job(
        asset_id,
        _key_idx=resolved_idx,
        _source_detail=detail,
        _motion_detail=motion,
        size=size,
        _admitted=True,
    )

    def run() -> scheduler.KeepClaims:
        process_job(asset_id, env)
        with _state_lock:
            job = _jobs.get(asset_id)
            return bool(job and job["status"] in statuses.HOLDS_CLAIMS)

    return scheduler.PreparedWork(run=run, assets=frozenset(assets), disk=disk)


def _update_unless_cancelled(asset_id: str, **changes) -> bool:
    """Apply changes atomically, unless the user already cancelled the job."""
    with _state_lock:
        job = _jobs.get(asset_id)
        if not job or job.get("_cancel"):
            return False
        job.update(changes)
        job["revision"] = next(_job_updates)
        return True


def _is_confirmed(asset_id: str) -> bool:
    with _state_lock:
        job = _jobs.get(asset_id)
        return bool(job and job.get("_confirmed"))


def _wait_log(asset_id: str, reason: scheduler.WaitReason) -> str:
    """Name the job holding a related asset, so a stalled wait is explained."""
    owner = scheduler.blocker(asset_id) if reason is scheduler.WaitReason.ASSET else None
    with _state_lock:
        job = _jobs.get(owner) if owner else None
        if not job:
            return reason.value
        name = job.get("name") or owner
        status = job["status"]
    if status == "review":
        return f"{reason.value}: {name} is awaiting review"
    return f"{reason.value}: {name} is being processed"


def _task_notify(asset_id: str, event: object) -> None:
    if event is scheduler.TaskEvent.PREPARING:
        # A queued job cancelled just as it was picked up must stay cancelled.
        if not _update_unless_cancelled(
            asset_id,
            status="queued_replace" if _is_confirmed(asset_id) else "preparing",
            log="Checking asset",
            started_at=utcnow_iso(),
        ):
            return
    elif isinstance(event, scheduler.WaitReason):
        if not _update_unless_cancelled(
            asset_id,
            status="queued_replace" if _is_confirmed(asset_id) else "queued",
            log=_wait_log(asset_id, event),
        ):
            return
    elif event is scheduler.TaskEvent.CANCELLED:
        update_job(asset_id, status="cancelled", log="Cancelled")
    elif event is scheduler.TaskEvent.SETTLED:
        unregister_proc(asset_id)
        update_job(asset_id, _source_detail=None, _motion_detail=None, _codec_checked=False)
        persist_if_terminal(asset_id)
        return
    emit_job_update(asset_id)
    broadcast_queue_update()


def _task_failed(asset_id: str, exc: Exception, confirmed: bool = False) -> None:
    if confirmed:
        fail_replacement(asset_id, f"Replace failed: {exc}")
    else:
        update_job(asset_id, status="error", log=f"Job failed: {exc}")
        emit_job_update(asset_id)
        broadcast_queue_update()


def schedule_job(asset_id: str) -> None:
    scheduler.submit(
        scheduler.Task(
            job_id=asset_id,
            prepare=lambda: _prepare_job(asset_id),
            notify=lambda event: _task_notify(asset_id, event),
            failed=lambda exc: _task_failed(asset_id, exc),
            cancelled=lambda: is_cancelled(asset_id),
        )
    )


def schedule_confirmation(asset_id: str, work: Callable[[], object]) -> None:
    def prepare():
        with _state_lock:
            job = dict(_jobs[asset_id])
        assets = {asset_id}
        if job.get("_video_id"):
            assets.add(job["_video_id"])

        def replace() -> scheduler.KeepClaims:
            update_job(asset_id, status="replacing", log="Replacing confirmed asset")
            emit_job_update(asset_id)
            work()
            return False

        return scheduler.PreparedWork(run=replace, assets=frozenset(assets))

    scheduler.submit(
        scheduler.Task(
            job_id=asset_id,
            prepare=prepare,
            priority=True,
            notify=lambda event: _task_notify(asset_id, event),
            failed=lambda exc: _task_failed(asset_id, exc, confirmed=True),
        )
    )
