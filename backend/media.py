"""Pure media tooling: ffprobe probing, HandBrake/ffmpeg command builders,
encoder/CPU capability detection, free-space checks and the CSV job log.
Holds no job state.
"""
import csv
import functools
import json
import os
import shutil
import subprocess

from backend.config import CSV_LOG, MIN_FREE_BYTES, WORK_DIR
from backend.state import _csv_lock, run_killable


def has_free_space(num_bytes):
    """True if the work dir has room for ~2.5x the asset (src + out + backup)."""
    try:
        need = int(num_bytes) * 5 // 2 + MIN_FREE_BYTES
        return shutil.disk_usage(WORK_DIR).free >= need, need
    except OSError:
        return True, 0



def _run_ffprobe(args, asset_id=None):
    """Run ffprobe with JSON output; return the parsed result or None.
    With a job's asset_id, cancelling that job stops the probe."""
    if not shutil.which("ffprobe"):
        return None
    cmd = ["ffprobe", "-v", "quiet", "-print_format", "json", *args]
    try:
        if asset_id:
            out = run_killable(cmd, asset_id, timeout=60, stderr=subprocess.DEVNULL)[1]
        else:
            out = subprocess.run(cmd, capture_output=True, text=True, timeout=60).stdout
        return json.loads(out or "{}")
    except (subprocess.SubprocessError, json.JSONDecodeError, OSError):
        return None


def _video_codec(data):
    for stream in data.get("streams", []):
        if stream.get("codec_type") == "video":
            return stream.get("codec_name")
    return None


# Plain containers only: a playlist format (HLS, DASH) would make ffprobe
# fetch the URLs inside it and send the API key header along.
_REMOTE_PROBE_FORMATS = "mov,matroska,avi,mpegts,asf,flv,mpeg"


def probe_remote_codec(url, headers):
    """Return the video codec of a file served over HTTP, or None.

    ffprobe reads only the container header through range requests, so this
    takes seconds even for a multi-gigabyte original. TLS is verified because
    ffprobe does not by default and the headers carry the API key.
    """
    header_lines = "".join(f"{name}: {value}\r\n" for name, value in headers.items())
    data = _run_ffprobe(["-tls_verify", "1", "-format_whitelist", _REMOTE_PROBE_FORMATS,
                         "-headers", header_lines, "-probesize", "65536",
                         "-analyzeduration", "0", "-show_streams", url])
    return _video_codec(data) if data else None


def ffprobe_info(path):
    """Return (codec, duration_seconds) for a media file via ffprobe."""
    data = _run_ffprobe(["-show_format", "-show_streams", path])
    if data is None:
        return None, None
    codec = _video_codec(data)
    duration = None
    fmt = data.get("format", {})
    if fmt.get("duration") is not None:
        try:
            duration = float(fmt["duration"])
        except (TypeError, ValueError):
            duration = None
    return codec, duration


def probe_image(path, asset_id=None):
    """Return (width, height, pix_fmt) of an image, or Nones when ffprobe can't read it."""
    data = _run_ffprobe(["-select_streams", "v:0", "-show_streams", path], asset_id) or {}
    stream = (data.get("streams") or [{}])[0]
    return stream.get("width"), stream.get("height"), stream.get("pix_fmt")


def jpeg_pix_fmt(src, chroma="source", asset_id=None):
    """The mjpeg pixel format for a JPEG made from `src`.

    "444" and "420" force that subsampling. "source" keeps a JPEG source's
    4:2:0 or 4:2:2 and gives everything else (RGB, 16-bit, CMYK) full 4:4:4.
    Grayscale has no colour to lose, so it takes the smaller 4:2:0.
    """
    if chroma == "444":
        return "yuvj444p"
    if chroma == "420":
        return "yuvj420p"
    source = (probe_image(src, asset_id)[2] or "").replace("yuvj", "yuv")
    if source.startswith("gray") or source == "yuv420p":
        return "yuvj420p"
    if source == "yuv422p":
        return "yuvj422p"
    return "yuvj444p"


# Maps a resolution choice to a bounding-box edge (px). HandBrake's
# --maxWidth/--maxHeight only ever downscale (never upscale) and preserve aspect
# ratio, so setting both to the same value caps the *long* edge regardless of
# orientation: a 3840×2160 clip → 1920×1080, a 2160×3840 portrait → 1080×1920.
RESOLUTION_LONG_EDGE = {
    "2160": 3840,   # 4K
    "1440": 2560,   # 1440p
    "1080": 1920,   # 1080p
    "720": 1280,    # 720p
    "480": 854,     # 480p
}


# Encoder catalog. Each friendly `id` maps to a HandBrake `-e` name (`hb`), a
# display `label`, whether it's hardware-accelerated (`hw`), a quality spec and
# (software encoders only) the encoder option used to cap the CPU thread count.
#
# Quality scales differ per encoder, so the UI reads min/max/default and the
# `qbetter` direction from here:
#   - "low"  : RF/CRF/QP style, lower number = better quality (x265/x264/NVENC…)
#   - "high" : VideoToolbox constant quality 0–100, higher = better
#
# `qterm` is HandBrake's name for the scale. `qbands` are the four cutoffs the
# UI uses for its plain-language labels, from best to worst quality: values up
# to (or, for "high", down to) each cutoff read as near-lossless, high quality,
# balanced and smaller; anything past the last is visibly softer. The savings
# estimate also maps these cutoffs onto x265's 20/23/26/29.
#
# `threadopt` is the HandBrake `--encopts` key that sets the thread/worker count
# for that software encoder (verified: x265 `pools`, SVT-AV1 `lp`). HandBrake
# manages x264 threading itself and ignores `threads`, so x264 (and every HW
# encoder, where the GPU does the work) leave this None — no core control shown.
_RF_BANDS = (20, 23, 26, 29)

ENCODER_CATALOG = [
    {"id": "x265",       "hb": "x265",       "label": "HEVC (x265, CPU)",
     "hw": False, "qmin": 18, "qmax": 32, "qdefault": 24, "qbetter": "low",  "threadopt": "pools",
     "qterm": "RF", "qbands": _RF_BANDS},
    {"id": "svt_av1",    "hb": "svt_av1",    "label": "AV1 (SVT, CPU)",
     "hw": False, "qmin": 18, "qmax": 45, "qdefault": 30, "qbetter": "low",  "threadopt": "lp",
     "qterm": "RF", "qbands": (24, 28, 32, 37)},
    {"id": "x264",       "hb": "x264",       "label": "H.264 (x264, CPU)",
     "hw": False, "qmin": 18, "qmax": 32, "qdefault": 22, "qbetter": "low",  "threadopt": None,
     "qterm": "RF", "qbands": _RF_BANDS},
    {"id": "vt_h265",    "hb": "vt_h265",    "label": "HEVC (Apple VideoToolbox)",
     "hw": True,  "qmin": 1,  "qmax": 100, "qdefault": 60, "qbetter": "high", "threadopt": None,
     "qterm": "CQ", "qbands": (75, 60, 45, 30)},
    {"id": "nvenc_h265", "hb": "nvenc_h265", "label": "HEVC (NVIDIA NVENC)",
     "hw": True,  "qmin": 18, "qmax": 40, "qdefault": 24, "qbetter": "low",  "threadopt": None,
     "qterm": "CQ", "qbands": _RF_BANDS},
    {"id": "qsv_h265",   "hb": "qsv_h265",   "label": "HEVC (Intel QSV)",
     "hw": True,  "qmin": 18, "qmax": 40, "qdefault": 24, "qbetter": "low",  "threadopt": None,
     "qterm": "ICQ", "qbands": _RF_BANDS},
    {"id": "vaapi_hevc", "hb": "vaapi_hevc", "label": "HEVC (VAAPI)",
     "hw": True,  "qmin": 18, "qmax": 40, "qdefault": 24, "qbetter": "low",  "threadopt": None,
     "qterm": "QP", "qbands": _RF_BANDS},
    {"id": "vaapi_h264", "hb": "vaapi_h264", "label": "H.264 (VAAPI)",
     "hw": True,  "qmin": 18, "qmax": 40, "qdefault": 22, "qbetter": "low",  "threadopt": None,
     "qterm": "QP", "qbands": _RF_BANDS},
    # HandBrake passes `-q` directly as AV1's 0–255 q_idx for vaapi_av1 (not 0–63 like svt_av1).
    # The AV1 quantizer maps to q_idx at about 4x, hence the bands.
    {"id": "vaapi_av1",  "hb": "vaapi_av1",  "label": "AV1 (VAAPI)",
     "hw": True,  "qmin": 60, "qmax": 160, "qdefault": 110, "qbetter": "low", "threadopt": None,
     "qterm": "QP", "qbands": (80, 92, 104, 116)},
    {"id": "vce_h265",   "hb": "vce_h265",   "label": "HEVC (AMD VCE)",
     "hw": True,  "qmin": 18, "qmax": 40, "qdefault": 24, "qbetter": "low",  "threadopt": None,
     "qterm": "CQ", "qbands": _RF_BANDS},
]

_CATALOG_BY_ID = {e["id"]: e for e in ENCODER_CATALOG}


def encoder_spec(encoder):
    """Catalog entry for a friendly encoder id, defaulting to x265."""
    return _CATALOG_BY_ID.get(encoder, _CATALOG_BY_ID["x265"])


@functools.lru_cache(maxsize=1)
def _handbrake_encoder_names():
    """Parse the `-e/--encoder` block of `HandBrakeCLI --help` into a name set.

    Different HandBrake builds ship different encoders (e.g. vt_* only on macOS,
    nvenc_*/qsv_* only on HW-enabled Linux builds), so we ask the binary rather
    than assume. Cached: the answer can't change without restarting the process.
    """
    hb = shutil.which("HandBrakeCLI")
    if not hb:
        return frozenset()
    try:
        out = subprocess.run([hb, "--help"], capture_output=True, text=True, timeout=30)
    except (subprocess.SubprocessError, OSError):
        return frozenset()
    text = (out.stdout or "") + "\n" + (out.stderr or "")
    names, in_block = set(), False
    for line in text.splitlines():
        if "Select video encoder" in line:
            in_block = True
            continue
        if in_block:
            token = line.strip()
            # The list is a contiguous block of single-token, indented names;
            # the next option line ("--encoder-preset …") or any blank ends it.
            if not token or " " in token or token.startswith("-"):
                break
            names.add(token)
    return frozenset(names)


def available_encoders():
    """Catalog entries (UI-facing fields) the running HandBrake build supports."""
    names = _handbrake_encoder_names()
    return [
        {"id": e["id"], "label": e["label"], "hw": e["hw"],
         "qmin": e["qmin"], "qmax": e["qmax"], "qdefault": e["qdefault"],
         "qbetter": e["qbetter"], "qterm": e["qterm"], "qbands": list(e["qbands"]),
         "cores": bool(e["threadopt"])}
        for e in ENCODER_CATALOG if e["hb"] in names
    ]


@functools.lru_cache(maxsize=1)
def cpu_count():
    """Usable CPU count for the encode worker (the preflight max for core choice).

    Prefers the affinity mask (honours Linux cgroup/`taskset` limits) and falls
    back to the logical CPU count on platforms without sched_getaffinity (macOS).
    """
    try:
        return max(1, len(os.sched_getaffinity(0)))
    except AttributeError:
        return max(1, os.cpu_count() or 1)


def build_handbrake_cmd(src, out, encoder, quality, preset, resolution="original", threads=None):
    spec = encoder_spec(encoder)
    cmd = ["HandBrakeCLI", "-i", src, "-o", out,
           "-e", spec["hb"], "-q", str(quality)]
    # Presets and CPU-thread caps only apply to the software encoders; hardware
    # encoders ignore both (the GPU media engine does the work).
    if not spec["hw"] and preset:
        cmd += ["--encoder-preset", str(preset)]
    if not spec["hw"] and spec["threadopt"] and threads:
        cmd += ["--encopts", f"{spec['threadopt']}={int(threads)}"]
    edge = RESOLUTION_LONG_EDGE.get(str(resolution))
    if edge:
        cmd += ["--maxWidth", str(edge), "--maxHeight", str(edge)]
    cmd += ["--optimize"]
    return cmd


def build_cjxl_cmd(src, out, threads=None, distance=0, effort=7):
    """Keep JPEG reconstruction at zero distance; re-encode pixels above zero."""
    cmd = ["cjxl", src, out, f"--lossless_jpeg={0 if distance > 0 else 1}",
           f"--distance={distance}", f"--effort={effort}"]
    if threads:
        cmd.append(f"--num_threads={int(threads)}")
    return cmd


def image_preview_path(out):
    """Path of the disposable browser preview associated with an encoded file."""
    return out + ".preview.png"


def build_ffmpeg_image_cmd(src, out, quality, pix_fmt="yuvj420p"):
    """Re-encode an image to JPEG via ffmpeg.

    `quality` maps to ffmpeg's -q:v (2 = best/largest, 31 = worst/smallest).
    EXIF/orientation metadata is preserved with -map_metadata. An explicit
    JPEG-compatible `pix_fmt` (see jpeg_pix_fmt) is required for sources that
    decode to 16-bit / RGB / CMYK (large JPEGs, RAW/DNG previews), because
    the mjpeg encoder rejects those otherwise.
    """
    return ["ffmpeg", "-y", "-noautorotate", "-i", src,
            "-map_metadata", "0", "-q:v", str(quality),
            "-pix_fmt", pix_fmt, out]


def append_csv_log(row):
    try:
        os.makedirs(WORK_DIR, exist_ok=True)
        with _csv_lock:
            exists = os.path.isfile(CSV_LOG)
            with open(CSV_LOG, "a", newline="") as fh:
                writer = csv.writer(fh)
                if not exists:
                    writer.writerow(
                        [
                            "timestamp",
                            "asset_id",
                            "name",
                            "codec",
                            "old_size",
                            "new_size",
                            "savings",
                            "status",
                        ]
                    )
                writer.writerow(row)
    except OSError:
        pass
