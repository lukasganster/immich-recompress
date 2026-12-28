"""Find JPEG XL photos known to be lossless by reading only the start of each file."""

import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor

import requests

from backend import db
from backend.config import HTTP_TIMEOUT
from backend.immich_api import _key_env_for_asset, immich_headers
from backend.state import _jxl_inflight, _jxl_inflight_lock

# The header usually fits in 64 KB. A large Exif or JPEG reconstruction box
# before the codestream can push it further, so retry once with 1 MB.
PREFIX_SIZES = (64 * 1024, 1024 * 1024)

# Shared by every request, so the number of downloads at once stays bounded.
_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="jxl-probe")


def parse_jxlinfo(output):
    """True for a JPEG repack, False for lossy, None when unknown.

    "(possibly) lossless" only means the file keeps its original colour profile.
    Lossy modular files print it too, so it proves nothing on its own."""
    if "JPEG bitstream reconstruction data" in output:
        return True
    for line in output.splitlines():
        if line.startswith("JPEG XL image,"):
            if "lossy" in [field.strip() for field in line.split(",")]:
                return False
    return None


def _read_prefix(env, asset_id, limit):
    """Read at most `limit` bytes, even when the server ignores the Range header."""
    headers = {**immich_headers(env), "Accept-Encoding": "identity",
               "Range": f"bytes=0-{limit - 1}"}
    data = bytearray()
    with requests.get(f"{env['url']}/api/assets/{asset_id}/original", headers=headers,
                      stream=True, timeout=HTTP_TIMEOUT) as resp:
        if resp.status_code not in (200, 206):
            return None
        for chunk in resp.iter_content(chunk_size=64 * 1024):
            data += chunk[:limit - len(data)]
            if len(data) >= limit:
                break
    return bytes(data)


def _jxlinfo(data):
    # jxlinfo may exit non-zero on a cut file after printing the header.
    result = subprocess.run(["jxlinfo", "/dev/stdin"], input=data, capture_output=True,
                            timeout=60, check=False)
    return (result.stdout + result.stderr).decode(errors="replace")


def _classify(env, asset_id, size):
    """Return (verdict, settled, parsed). Settled means the reads worked, so the verdict
    can be cached. Parsed means jxlinfo read the header, so asking again won't help."""
    if not shutil.which("jxlinfo"):
        return None, False, False
    parsed = False
    for limit in PREFIX_SIZES:
        try:
            data = _read_prefix(env, asset_id, limit)
            if not data:
                return None, False, False
            info = _jxlinfo(data)
        except (requests.RequestException, OSError, subprocess.SubprocessError):
            return None, False, False
        verdict = parse_jxlinfo(info)
        # The JPEG reconstruction box can follow the image header, but only in a
        # container, so a bare codestream needs no second read.
        parsed = "JPEG XL image," in info
        bare = parsed and "file format container" not in info
        if verdict is not None or bare or len(data) < limit or (size and limit >= size):
            return verdict, True, parsed
    return None, True, parsed


def classify_jxl(env, asset_id, size):
    """Classify one JXL original through the owner's key; None when it can't tell."""
    return _classify(env, asset_id, size)[0]


def _probe(env, asset_id, size):
    try:
        verdict, settled, parsed = _classify(env, asset_id, size)
        # An unknown is cached too, so a file that fails both reads isn't fetched on every load.
        if settled:
            db.save_jxl_lossless(asset_id, size, verdict, retry=not parsed)
        return verdict
    except Exception:  # noqa: BLE001 an unexpected failure counts as unknown, not a failed list
        return None
    finally:
        with _jxl_inflight_lock:
            _jxl_inflight.pop((asset_id, size), None)


def lossless_jxl_only(env, summaries):
    """Keep JXL summaries known to be lossless, using and filling the SQLite cache.

    Returns the kept summaries and how many JXLs may be lossless but aren't confirmed.
    """
    jxls = [summary for summary in summaries if summary.get("format") == "JXL"]
    cached = db.jxl_lossless_cached_many([(summary["id"], summary["size"]) for summary in jxls])
    pending = {}
    with _jxl_inflight_lock:
        for summary in jxls:
            key = (summary["id"], summary["size"])
            if key[0] in cached:
                continue
            # A probe already running for this asset, from another request, is shared.
            if key not in _jxl_inflight:
                _jxl_inflight[key] = _pool.submit(_probe, _key_env_for_asset(env, key[0]), *key)
            pending[key[0]] = _jxl_inflight[key]
    kept, unconfirmed = [], 0
    for summary in jxls:
        aid = summary["id"]
        verdict = cached[aid] if aid in cached else pending[aid].result()
        unconfirmed += verdict is None
        if verdict:
            kept.append(summary)
    return kept, unconfirmed
