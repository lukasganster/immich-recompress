"""Decode photos to a PNG intermediate and carry their metadata to the encoded file."""

import json
import math
import os
import re
import shutil
import subprocess

from backend.config import JPEG_PHOTO_EXTS, RAW_PHOTO_EXTS
from backend.media import probe_image
from backend.state import run_killable

# Single-frame formats ffmpeg decodes in full. HEIC and AVIF can be tiled and
# GIF animated, and ffmpeg would keep only one tile or frame of them.
FFMPEG_PHOTO_EXTS = JPEG_PHOTO_EXTS | {"bmp", "dib", "png", "tif", "tiff", "webp"}

# ffmpeg filter that turns pixels stored with this EXIF orientation upright.
_UPRIGHT = {2: "hflip", 3: "hflip,vflip", 4: "vflip", 5: "transpose=0",
            6: "transpose=1", 7: "transpose=3", 8: "transpose=2"}


def _run(cmd, asset_id):
    return run_killable(cmd, asset_id)


def _probe(cmd, asset_id):
    """stdout of a tool that only reads, or None when it fails, times out or the
    job is cancelled. stderr is dropped, so a warning can't end up in parsed output."""
    rc, output = run_killable(cmd, asset_id, timeout=60, stderr=subprocess.DEVNULL)
    return output if rc == 0 else None


def _last_line(output, tool):
    lines = [line for line in output.splitlines() if line.strip()]
    return lines[-1] if lines else f"{tool} failed"


def _read_tags(path, asset_id, *tags, groups="-G0"):
    """First value of each tag per group ("EXIF:DateTimeOriginal"), plus every
    warning. None when exiftool fails, so callers never mistake that for no tags."""
    output = _probe(["exiftool", "-a", groups, "-s", "-n", "-Warning",
                     *[f"-{t}" for t in tags], path], asset_id)
    if output is None:
        return None
    values, warnings = {}, []
    for line in output.splitlines():
        group, _, rest = line.lstrip("[").partition("]")
        name, _, value = rest.partition(":")
        name, value = name.strip(), value.strip()
        if name == "Warning":
            warnings.append(value)
        else:
            values.setdefault(f"{group.strip()}:{name}", value)
    return values, warnings


def decoder_for(fmt):
    """The tool that decodes this format, or None when it is missing or unsafe."""
    fmt = fmt.lower()
    if fmt == "jxl":
        tools = ("djxl",)
    elif fmt in RAW_PHOTO_EXTS:
        tools = ("dcraw_emu", "sips")
    elif fmt in FFMPEG_PHOTO_EXTS:
        tools = ("ffmpeg",)
    else:
        return None
    if not shutil.which("ffmpeg"):  # every decode ends with an ffmpeg pass
        return None
    return next((tool for tool in tools if shutil.which(tool)), None)


def needs_pixel_path(fmt, src_mp, max_mp):
    """JPEG input keeps its direct paths unless the megapixel cap applies.

    An unknown size with a cap set counts as over the cap."""
    if fmt.lower() not in JPEG_PHOTO_EXTS:
        return True
    return bool(max_mp) and (src_mp is None or src_mp > max_mp)


_JXL_CONTAINER = b"\0\0\0\x0cJXL \r\n\x87\n"
# First bytes of a file, and the extensions that go with them.
_SIGNATURES = (
    (b"\xff\xd8\xff", ("jpg", *JPEG_PHOTO_EXTS)),
    (b"\x89PNG\r\n\x1a\n", ("png",)),
    (b"\xff\x0a", ("jxl",)),
    (_JXL_CONTAINER, ("jxl",)),
    (b"GIF8", ("gif",)),
    (b"BM", ("bmp", "dib")),
    *((magic, ("tif", "tiff")) for magic in (b"II*\0", b"MM\0*", b"II+\0", b"MM\0+")),
)


def real_format(path, ext):
    """The format in the file's header, since the extension can be wrong. None when
    it is not one of ours. A RAW extension stands unless the header names another
    photo format: most RAW files are TIFFs inside, the rest have their own header."""
    ext = ext.lower()
    try:
        with open(path, "rb") as fh:
            head = fh.read(12)
    except OSError:
        return None
    if head[:4] == b"RIFF" and head[8:] == b"WEBP":
        return "webp"
    exts = next((exts for magic, exts in _SIGNATURES if head.startswith(magic)), ())
    if ext in exts or (ext in RAW_PHOTO_EXTS and (not exts or "tif" in exts)):
        return ext
    return exts[0] if exts else None


def _is_animated(path):
    """None when the file can't be read or a PNG ends before its image data."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(21)
            if head[12:16] == b"VP8X":   # WebP extended header, bit 1 = animation
                return len(head) > 20 and bool(head[20] & 2)
            if not head.startswith(b"\x89PNG\r\n\x1a\n"):
                return False
            fh.seek(8)
            # APNG declares acTL before the first IDAT. Walk the chunks, since text
            # chunks can hold either name or push acTL far into the file.
            while len(header := fh.read(8)) == 8:
                if header[4:] in (b"acTL", b"IDAT"):
                    return header[4:] == b"acTL"
                fh.seek(int.from_bytes(header[:4], "big") + 4, os.SEEK_CUR)  # data and CRC
    except OSError:
        pass
    return None


def still_problem(src, fmt, asset_id):
    """Why decoding would keep only part of the source, as (message, skip reason).
    ("", "") for a single still image."""
    fmt = fmt.lower()
    unreadable = ("Could not check the frames or pages of this photo", "unreadable")
    if fmt == "jxl":
        info = _probe(["jxlinfo", src], asset_id)
        if info is None:
            return unreadable
        animated = "JPEG XL animation" in info
    elif fmt in ("tif", "tiff"):
        read = _read_tags(src, asset_id, "ImageWidth", "SubfileType", groups="-G1")
        if read is None:
            return unreadable
        tags = read[0]
        # Reduced-resolution IFDs (SubfileType bit 0) are thumbnails, not pages.
        pages = [key for key in tags if re.fullmatch(r"IFD\d+:ImageWidth", key)
                 and not int(tags.get(key.replace("ImageWidth", "SubfileType"), "0") or 0) & 1]
        if len(pages) > 1:
            return "Multi-page TIFFs are not converted", "multi-page"
        # ffmpeg decodes the first image. RAW files saved as .tif keep a thumbnail there.
        if int(tags.get("IFD0:SubfileType") or 0) & 1:
            return "The first image in this TIFF is only a thumbnail", "thumbnail first"
        animated = False
    else:
        animated = _is_animated(src)
        if animated is None:
            return unreadable
    return ("Animated images are not converted", "animated") if animated else ("", "")


# Immich extracts a motion clip from a still carrying any of these tags
# (metadata.service.ts isMotionPhoto and applyMotionPhotos, v3.4.2).
_MOTION_MARKERS = (b"MicroVideo", b"MotionPhoto")
# Ultra HDR: the hdrgm XMP namespace, a Container GainMap item, or the ISO
# 21496-1 signature an MPF gain map image carries.
_GAIN_MAP_MARKERS = (b"hdrgm", b"GainMap", b"urn:iso:std:iso:ts:21496")


def _contains_marker(path, markers=_MOTION_MARKERS):
    """Scan the whole file: a missed marker would upload motion tags beside a real link."""
    overlap, previous = max(len(m) for m in markers) - 1, b""
    with open(path, "rb") as fh:
        while chunk := fh.read(1 << 20):
            window = previous + chunk
            if any(m in window for m in markers):
                return True
            previous = window[-overlap:]
    return False


def _jxl_boxes(path):
    """Types of a JPEG XL file's boxes, a compressed one by the type it holds.
    Empty for a bare codestream. Raises ValueError when a box size is invalid."""
    types = set()
    with open(path, "rb") as fh:
        if fh.read(12) != _JXL_CONTAINER:
            return types
        while len(header := fh.read(8)) == 8:
            size, kind, used = int.from_bytes(header[:4], "big"), header[4:], 8
            if size == 1:  # the real size follows as 64 bits
                size, used = int.from_bytes(fh.read(8), "big"), 16
            if kind == b"brob":
                kind, used = fh.read(4), used + 4
            types.add(kind)
            if size == 0:  # runs to the end of the file
                break
            if size < used:
                raise ValueError("Invalid JPEG XL box size")
            fh.seek(size - used, os.SEEK_CUR)
    return types


def has_gain_map(path, fmt, asset_id):
    """True for an Ultra HDR photo, None when that can't be checked. Judged from the
    bytes, so it needs no exiftool and covers every layout."""
    try:
        if fmt.lower() != "jxl":
            return _contains_marker(path, _GAIN_MAP_MARKERS)
        boxes = _jxl_boxes(path)
    except (OSError, ValueError):
        return None
    if b"jhgm" in boxes:  # JPEG XL's own gain map box
        return True
    if b"jbrd" not in boxes:
        return False
    # A repacked JPEG: cjxl compresses its tags, so look at the JPEG it restores.
    jpeg = path + ".jpg"
    rc, output = _run(["djxl", path, jpeg], asset_id)
    try:
        # djxl exits 0 even when it can't restore the JPEG and writes the pixels instead.
        if rc != 0 or "Reconstructed to JPEG" not in output:
            return None
        return _contains_marker(jpeg, _GAIN_MAP_MARKERS)
    except OSError:
        return None
    finally:
        _remove(jpeg)


def motion_trailer(path, asset_id, quick=True):
    """Length of the motion clip appended to a still: 0 when it has none, None
    when one is declared but the layout can't be confirmed.

    Only a MicroVideoOffset, or a Container directory holding exactly a Primary
    and a MotionPhoto item, is trusted, and only with an MP4 `ftyp` box right
    after the JPEG end marker at the cut. `quick` skips exiftool when no motion
    marker appears anywhere in the file. That only works for a JPEG: other formats
    can compress their tags."""
    try:
        size = os.path.getsize(path)
        if quick and not _contains_marker(path):
            return 0
    except OSError:
        return None
    output = _probe(
        ["exiftool", "-j", "-n", "-struct", "-MicroVideo", "-MicroVideoOffset", "-MotionPhoto",
         "-ContainerDirectory", "-MotionPhotoVideo", "-EmbeddedVideoType", path], asset_id)
    try:
        tags = json.loads(output or "")[0]
    except (ValueError, IndexError):
        tags = None
    if not isinstance(tags, dict):
        return None
    if not (tags.get("MicroVideo") or tags.get("MotionPhoto") or tags.get("MotionPhotoVideo")
            or tags.get("EmbeddedVideoType") == "MotionPhoto_Data"):
        return 0
    length = None
    if tags.get("MicroVideo"):
        length = tags.get("MicroVideoOffset")
    elif tags.get("MotionPhoto") and isinstance(tags.get("ContainerDirectory"), list):
        items = [(entry or {}).get("Item") or {} for entry in tags["ContainerDirectory"]]
        if [item.get("Semantic") for item in items] == ["Primary", "MotionPhoto"] \
                and not items[1].get("Padding"):
            length = items[1].get("Length")
    if isinstance(length, bool) or not isinstance(length, int) or not 2 < length < size - 2:
        return None
    try:
        with open(path, "rb") as fh:
            fh.seek(size - length - 2)
            cut = fh.read(10)
    except OSError:
        return None
    return length if cut[:2] == b"\xff\xd9" and cut[6:10] == b"ftyp" else None


def strip_motion(src, dst, length, asset_id):
    """Write src without its last `length` bytes and without the motion tags,
    so Immich won't look for a clip that is gone. Returns (ok, error)."""
    try:
        with open(src, "rb") as fh, open(dst, "wb") as out:
            remaining = os.path.getsize(src) - length
            while remaining > 0:
                chunk = fh.read(min(remaining, 1 << 20))
                if not chunk:
                    break
                out.write(chunk)
                remaining -= len(chunk)
    except OSError as exc:
        return False, str(exc)
    rc, output = _run(["exiftool", "-overwrite_original", "-XMP-GCamera:MicroVideo*=",
                       "-XMP-GCamera:MotionPhoto*=", "-XMP-GContainer:all=", dst], asset_id)
    if rc != 0:
        return False, _last_line(output, "exiftool")
    if motion_trailer(dst, asset_id, quick=False) != 0:
        return False, "The motion tags could not be removed"
    return True, ""


def has_transparency(path, asset_id):
    """True when any pixel is less than fully opaque, palette tRNS included,
    or when that can't be checked."""
    # signalstats has no 16-bit gray input, and 8-bit rounds 65534 up to opaque. So a
    # 16-bit PNG (the big-endian formats) first maps every value below 65535 to 0.
    pix_fmt = probe_image(path, asset_id)[2]
    if not pix_fmt:
        return True
    deep = pix_fmt.endswith("be")
    alpha = ("format=rgba64le,alphaextract,lut=c0='if(lt(val,65535),0,65535)',format=gray" if deep
             else "format=rgba,alphaextract")
    rc, output = _run(["ffmpeg", "-v", "error", "-i", path, "-vf",
                       f"{alpha},signalstats,metadata=print:key=lavfi.signalstats.YMIN:file=-",
                       "-f", "null", "-"], asset_id)
    lowest = [int(value) for value in re.findall(r"YMIN=(\d+)", output)]
    return rc != 0 or not lowest or min(lowest) < (128 if deep else 255)


def decode_to_png(src, fmt, out_png, max_mp, asset_id):
    """Write upright pixels at the source's bit depth, with its ICC profile, to out_png.

    Downscales to max_mp megapixels when the source is larger. Returns (ok, error)."""
    decoder = decoder_for(fmt)
    if not decoder:
        return False, f"No decoder for {fmt.upper()}"
    stage, filters = src, []
    if decoder != "ffmpeg":
        stage = out_png + (".png" if decoder == "djxl" else ".tiff")
        cmd = {"djxl": ["djxl", src, stage],
               "dcraw_emu": ["dcraw_emu", "-T", "-6", "-w", "-Z", stage, src],
               "sips": ["sips", "-s", "format", "tiff", src, "--out", stage]}[decoder]
        rc, output = _run(cmd, asset_id)
        if rc != 0 or not os.path.isfile(stage):
            _remove(stage)
            return False, _last_line(output, decoder)
    if decoder in ("ffmpeg", "sips"):
        # djxl and dcraw_emu already turn the pixels upright; these keep the tag.
        read = _read_tags(src, asset_id, "Orientation")
        if read is None:
            return False, "Could not read the orientation of the original"
        orientation = read[0].get("EXIF:Orientation") or read[0].get("XMP:Orientation", "1")
        if orientation.isdigit() and int(orientation) in _UPRIGHT:
            filters.append(_UPRIGHT[int(orientation)])
    width, height, _ = probe_image(stage, asset_id)
    if not width or not height:
        if stage != src:
            _remove(stage)
        return False, "Could not read the image size"
    if max_mp and width * height > max_mp * 1e6:
        scale = math.floor(math.sqrt(max_mp * 1e6 / (width * height)) * 1e6) / 1e6
        filters.append(f"scale=trunc(iw*{scale}):trunc(ih*{scale}):flags=lanczos")
    cmd = ["ffmpeg", "-y", "-v", "error", "-noautorotate", "-i", stage, "-frames:v", "1"]
    if filters:
        cmd += ["-vf", ",".join(filters)]
    rc, output = _run(cmd + [out_png], asset_id)
    if stage != src:
        _remove(stage)
    if rc != 0 or not os.path.isfile(out_png) or os.path.getsize(out_png) == 0:
        return False, _last_line(output, "ffmpeg")
    return True, ""


def _remove(path):
    try:
        os.remove(path)
    except OSError:
        pass


def copy_metadata(src, dst, asset_id):
    """Copy every tag from src to dst, then mark dst upright and fix its size tags.

    decode_to_png always writes upright pixels, so Orientation becomes 1. Fails
    when the capture date did not make it across, whatever exiftool returned."""
    if not shutil.which("exiftool"):
        return False, "exiftool is not installed"
    checked = ("DateTimeOriginal", "CreateDate", "GPSLatitude", "GPSLongitude")
    read = _read_tags(src, asset_id, *checked)
    if read is None:
        return False, "Could not read the metadata of the original"
    before, warnings = read
    if any("Brotli" in warning for warning in warnings):
        return False, "exiftool cannot read the compressed metadata (install libio-compress-brotli-perl)"
    commands = [
        ["exiftool", "-overwrite_original", "-tagsFromFile", src, "-all:all", dst],
        # -wm w only updates tags that exist, so nothing new is added.
        ["exiftool", "-overwrite_original", "-wm", "w", "-Orientation#=1", "-tagsFromFile", "@",
         "-ExifIFD:ExifImageWidth<File:ImageWidth", "-ExifIFD:ExifImageHeight<File:ImageHeight",
         "-XMP-exif:PixelXDimension<File:ImageWidth", "-XMP-exif:PixelYDimension<File:ImageHeight",
         "-XMP-tiff:ImageWidth<File:ImageWidth", "-XMP-tiff:ImageLength<File:ImageHeight", dst],
    ]
    for cmd in commands:
        rc, output = _run(cmd, asset_id)
        if rc != 0:
            return False, _last_line(output, "exiftool")
    read = _read_tags(dst, asset_id, *checked)
    if read is None:
        return False, "Could not read the metadata of the new file"
    after = read[0]
    # Compare within one group: an XMP date can carry a time zone the EXIF one lacks.
    date = next((key for key in ("EXIF:DateTimeOriginal", "EXIF:CreateDate",
                                 "XMP:DateTimeOriginal", "XMP:CreateDate") if before.get(key)), None)
    if date and after.get(date) != before[date]:
        return False, "The capture date was not copied to the new file"
    for name in ("GPSLatitude", "GPSLongitude"):
        key = next((f"{group}:{name}" for group in ("EXIF", "XMP") if before.get(f"{group}:{name}")),
                   None)
        if key and after.get(key) != before[key]:
            return False, "The GPS position was not copied to the new file"
    return True, ""
