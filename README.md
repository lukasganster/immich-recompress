<img src="frontend/public/logo.svg" alt="Immich Recompress logo" width="72" />

# Immich Recompress

Find the large videos and photos in your [Immich](https://immich.app/) library,
**recompress** them and replace the originals after you have reviewed the result.

**Works with Immich 3 and Immich 4.** Both major versions are supported, see
[Requirements](#requirements).

<p align="center">
  <img src="screenshots/immich-recompress-demo.gif" alt="Immich Recompress workflow: select media, watch a video in the detail panel, encode it, and review the result" width="100%" />
</p>

## Features

- Browse videos, photos or Live Photos, filtered by size, capture date, album,
  people and location. People can be included or excluded. Videos can be sorted
  by average bitrate, derived from file size and duration.
- Narrow photos by a size range (min and max MB), a megapixel range, and file
  format (one toggle per format found, for example TIFF or DNG plus CR2).
  **JPEG XL: lossless only** lists JPEG XL files repacked from a JPEG without
  loss, by reading the first part of each file, and caches the answer. Other
  files can't be confirmed from their header, even ones encoded at distance 0,
  so they are left out and counted.
- A finished library scan is kept until you press **Rescan** or apply **Select
  media**, so new uploads in Immich show up only then. Paging, sorting, searching
  and the format filter reuse it. The last 8 scans are kept in memory, and a
  restart clears them.
- Re-encode videos with HandBrake (x264 / x265 / AV1, optional resolution cap),
  on the GPU when available. See [Hardware acceleration](#hardware-acceleration).
  The quality labels and savings estimate follow each encoder's own scale.
- Skip videos whose codec is on the skip list (for example HEVC). The codec is
  probed before the download, and every skipped job shows why it was skipped.
- Recompress JPEGs to a target size, or convert them to JPEG XL with configurable
  distance (0 to 25). Distance 0 is the default and preserves exact JPEG
  reconstruction (`djxl photo.jxl restored.jpg`). Positive distances use lossy
  compression; 1 aims to be visually lossless, and higher values trade quality
  for smaller files. Encoder effort (1 to 9, default 7) trades time for size:
  higher is slower and usually smaller. At distance 0 it does not change quality
  and makes little difference in size. At positive distances, 8 and 9 can need
  several GB of memory for a large photo, and some photos get larger than at 7.
- Convert TIFF, PNG, WebP, BMP, JPEG XL and RAW photos to JPEG or JPEG XL. RAW
  conversion is opt-in. Capture date, GPS and the rest of the metadata are
  copied with `exiftool`, and a job fails rather than replace a photo whose
  capture date or GPS didn't survive. HEIC, AVIF and GIF are skipped, and so
  are animated images and multi-page TIFFs, so no frame or page is lost. The
  file's contents decide the format, so a PNG named `.jpg` is treated as a PNG.
- Cap photos at a **Max megapixels** size; larger photos are downscaled with
  their aspect ratio kept. **JPEG chroma** matches the source by default, so a
  4:4:4 photo stays 4:4:4; it can also force 4:4:4 or the smaller 4:2:0.
- Only replace a photo or video when the result is smaller: that is the
  **Min. Savings** setting. At 0, any smaller result counts; a result that
  isn't smaller is always skipped.
- Replacing a Live Photo's still (from the Photos tab) follows the **Motion
  video** setting: Remove trashes the motion video with the old still, and Keep
  links the existing motion video to the new photo, so it stays a Live Photo.
  Recompress also re-encodes the motion video with the Video settings. The
  still and the video each have to pass Min. Savings on their own: only the
  parts that pass are replaced, and the review plays the new video. If the
  photo's motion video changes after the review, nothing is replaced. A Google
  motion photo (`MVIMG`) has its clip cut off before encoding, since Immich
  already keeps the clip as the linked video; the local backup keeps the full
  file. A clip Immich hasn't extracted is only dropped with Remove, and a layout
  that can't be confirmed is skipped.
- Ultra HDR photos (a JPEG with a gain map for HDR screens, or a JPEG XL packed
  from one) are skipped, since converting them would lose the HDR.
- Optionally tag replaced videos and photos in Immich and leave tagged assets out
  of later scans. See [Tagging recompressed assets](#tagging-recompressed-assets).
- Strip the hidden motion video from Live Photos.
- **Review** every result (size, savings, preview) before it replaces the original.
  **Replace all media** is available once every review page has been shown.
- Queue with live download and encode progress, configurable parallel jobs and
  persistent job history.

Replacing uploads the compressed file as a new asset, copies the original's
metadata, tags, albums, capture date and location, and moves the original to
the Immich trash. A local backup is kept until the replacement succeeds.

## Requirements

- An Immich server with major version **3** or **4**. The album, people, location
  and tag filters need Immich 3.2 or later, everything else works from 3.0.
- An **admin** API key for it. Several keys (comma-separated) let you browse
  several users' libraries; the library selector shows each owner's Immich
  profile picture.
- [`HandBrakeCLI`](https://handbrake.fr/), [`ffmpeg` / `ffprobe`](https://ffmpeg.org/)
  and, for JPEG XL, [`cjxl` / `djxl` / `jxlinfo`](https://github.com/libjxl/libjxl)
  on `PATH`. The lossless filter and JPEG XL originals need `jxlinfo`.
  Converting non-JPEG photos also needs [`exiftool`](https://exiftool.org/)
  with the `IO::Uncompress::Brotli` Perl module (Debian:
  `libimage-exiftool-perl libio-compress-brotli-perl`), and RAW needs
  `dcraw_emu` from [LibRaw](https://www.libraw.org/) (`libraw-bin`), or `sips`
  on macOS. The Docker image includes all of them.
- Docker, or for local dev: Python 3.9+ and Node 22.23.4 + [pnpm](https://pnpm.io/)

## Quick start

> ### Early development
>
> This may still contain bugs, so use it with caution: **I don't guarantee
> against data loss.** Also read [SECURITY.md](SECURITY.md) before exposing it.

### Docker

#### Using the published image (recommended)

Put this `docker-compose.yml` next to a `.env` that sets `IMMICH_URL` and
`IMMICH_API_KEY` (see [`.env.example`](.env.example)):

```yaml
services:
  immich-recompress:
    image: ghcr.io/lukasganster/immich-recompress:latest
    container_name: immich-recompress
    restart: unless-stopped
    env_file:
      - .env # set IMMICH_URL and IMMICH_API_KEY here
    environment:
      IMMICH_DB: /data/immich_recompress.db
    ports:
      # Bound to 127.0.0.1: this app has NO authentication and can replace/trash
      # Immich media: do not expose it without an authenticating reverse proxy.
      # See SECURITY.md.
      - "127.0.0.1:${PORT:-5050}:${PORT:-5050}"
    volumes:
      - immich-recompress-data:/data # history and settings SQLite DB
      - immich-recompress-backups:/tmp/immich_recompress_backup # pre-replace backups
      - immich-recompress-work:/tmp/immich_recompress_ui # download/encode scratch

volumes:
  immich-recompress-data:
  immich-recompress-backups:
  immich-recompress-work:
```

```bash
docker compose up -d
```

Then open <http://localhost:5050>. Pin a version such as `:1.7.0` instead of
`latest` for reproducible deploys.

#### Building from source

```bash
pnpm run env                    # creates .env; set IMMICH_URL and IMMICH_API_KEY in it
docker compose up -d --build
```

### Local

```bash
pnpm run setup                  # creates .venv with the Python deps
pnpm run env                    # creates .env; set IMMICH_URL and IMMICH_API_KEY in it
pnpm run install:frontend && pnpm run build:frontend
pnpm start                      # UI and API on http://127.0.0.1:5050
```

## Configuration

Set in `.env` (see [`.env.example`](.env.example)):

| Variable         | Required | Description                                          |
| ---------------- | -------- | ---------------------------------------------------- |
| `IMMICH_API_KEY` | yes      | Immich API key; comma-separate for multiple users    |
| `IMMICH_URL`     | yes      | Base URL of your Immich server                       |
| `PORT`           | no       | Listen port (default `5050`)                         |
| `HOST`           | no       | Dev-server bind address (default `127.0.0.1`)        |
| `IMMICH_DB`      | no       | SQLite history and server-settings path (default `./immich_recompress.db`) |

Set **Concurrent jobs** under **Compression settings > General** to process
1 to 8 jobs at once. The default is 1. The value is saved on the server and
shared by every browser session. Each job downloads, encodes and optionally
uploads its result; those stages can overlap across different jobs.

Increasing the value starts more jobs immediately. Lowering it lets running
jobs finish before admitting more. Reviews free their processing slots;
confirmed replacements use the same limit and get the next available slot
ahead of ordinary queued jobs. **CPU cores per job** still applies to each
software encode, so several encodes share the available CPU or GPU resources.

Jobs wait with **Waiting for disk space** when their estimated storage needs,
including reservations for running jobs, exceed the available space. The
scheduler retries automatically and does not delete existing files to make
room. Estimates are reserved conservatively until a job releases its slot.
Blocked jobs retain their priority while unrelated, eligible jobs can continue.
Related Live Photo assets stay protected until their review is resolved.
Active jobs and pending reviews remain in memory and are not resumed after
a server restart; the concurrency setting and finished history are retained.

### Tagging recompressed assets

Turn on **Tag recompressed assets** under **Compression settings > General** to
put a tag on every video and photo the app replaces. It is off by default. The
tag name is `Recompressed` unless you change it, and `/` creates nested tags such
as `Media/Recompressed`. The API key needs permission to read, create and assign
tags.

The replacement gets the tag together with the tags of the original. Skipped jobs
and jobs that do not replace the original are not tagged. If tagging fails, the
original is not moved to the trash. Assets that had no tags before take a few
seconds longer, or more on a busy server, because the app waits until Immich has
processed the tag before it goes on.

Live Photos are not tagged when their motion video is recompressed. The photo
itself is not replaced, and tagging it can make Immich link it to the original
motion video in the trash again.

To hide these assets later, tick **Leave out assets tagged "Recompressed"** in
**Select media**. This needs Immich 3.2 or later, like the album, people and
location filters. The tag is looked up by its full name in each selected library,
and assets you tagged yourself are left out too. A parent tag such as `Media` also
leaves out assets tagged with its children, such as `Media/Recompressed`. The
motion video of a tagged Live Photo is left out of the video list as well. Assets
that were recompressed while the setting was off do not carry the tag.

## Hardware acceleration

The encoder list comes from your `HandBrakeCLI` build, so it only shows what
works. Hardware encoders are much faster; software encoders compress best and
let you limit the CPU cores.

| Platform | Hardware encoder | How to enable |
| -------- | ---------------- | ------------- |
| macOS | Apple VideoToolbox | Works out of the box. |
| Linux + Intel/AMD | QSV / VAAPI | Pass `/dev/dri` (below) + a HandBrake build with QSV/VAAPI. |
| Linux + NVIDIA | NVENC | [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html) + GPU reservation (below) + a HandBrake build with NVENC. |

The stock Docker image ships a HandBrake build **without** GPU encoders. With a
build that has them, pass the GPU through:

```yaml
services:
  immich-recompress:
    devices:
      - /dev/dri:/dev/dri          # Intel/AMD (QSV / VAAPI)
    deploy:                         # NVIDIA NVENC (needs the Container Toolkit)
      resources:
        reservations:
          devices:
            - { driver: nvidia, count: all, capabilities: [gpu] }
```

## Contributing & license

Contributions welcome. See [CONTRIBUTING.md](CONTRIBUTING.md). Licensed under
the [MIT License](LICENSE).

[![Buy Me a Coffee](https://img.shields.io/badge/Buy%20Me%20a%20Coffee-support-FFDD00?logo=buymeacoffee&logoColor=black)](https://buymeacoffee.com/lukasganster)
