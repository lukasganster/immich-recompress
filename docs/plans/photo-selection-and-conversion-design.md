# Photo selection and conversion

## Why

The owner wants to recompress a photo library in passes, picking photos by size, resolution or format. One example: every photo under X MB goes to JPEG XL, bigger ones to another codec. Another: lossless JPEG XL files get re-encoded to lossy. TIFFs and RAW files are skipped today because only JPEG input is accepted. That has to change.

## Goals

- Select photos by a size range, not only a minimum.
- Select photos by a megapixel range.
- Filter the scanned list by file format, several at once (TIFF, or DNG plus CR2).
- Find JPEG XL files known to be lossless.
- Re-encode non-JPEG photos (TIFF, PNG, WebP, JXL, RAW) to JPEG XL or JPEG.
- Cap the output resolution in megapixels.
- Page the review bench.

## Non-goals

- Video changes. The new size max is wired for photos and Live Photo motion clips only.
- A denser review layout. The cards stay as they are, only paged.
- New output formats beyond JPEG and JPEG XL.
- HEIC, AVIF and GIF input. ffmpeg can return a single tile of a tiled HEIC or AVIF, or one frame of a GIF, so these are skipped.

## Anti-goals

- Losing capture dates, GPS or orientation on a replaced photo. A conversion that can't keep the metadata must fail the job and leave the original untouched.
- Replacing anything the user didn't see. Paging the bench must not change what "Replace all" covers or let an unseen review be confirmed.

## Approaches

For format conversion we considered two ways. One adds a special-case path for each input format. The other decodes every non-trivial input to a 16-bit PNG intermediate and runs one encode step on that. We picked the second: it gives one place for the resize cap and one for metadata copying, and adding a format means adding a decoder, not a whole path.

For lossless JPEG XL detection we considered three places. A job-time guard is cheap but leaves the list inaccurate. A full download during the scan is accurate but slow. A partial download during the scan: fetch the first 64 KB of each JXL with a Range request, then run `jxlinfo`. The owner picked browse-time filtering, and the partial download keeps it affordable. Results are cached per asset in SQLite.

For the format filter, the scan's result is the only reliable list of formats present. So the filter lives in the media grid filter bar, populated from the scan response, and applies to the cached scan without a rescan.

All the new filters (max MB, megapixels, format, lossless JPEG XL) run in `routes.py` on the cached scan result, so changing them never rescans. The lossless probe runs last, after the cheaper filters, because it downloads part of each JXL.

For RAW on Linux we picked `dcraw_emu` from Debian's `libraw-bin`. `sips` stays as the macOS fallback.

## Decisions

### Select media dialog

- The photo threshold becomes a range with min MB and max MB. A blank max means no upper bound. The same range applies to the motion clip size on the Live Photo tab. Backend param `max_mb`.
- Min and max megapixels, computed from `exifImageWidth * exifImageHeight` in the scan data Immich already returns. Assets without dimensions are excluded when either bound is set. Backend params `min_mp` and `max_mp`.
- A "JPEG XL: lossless only" checkbox (backend param `jxl_lossless=1`). It keeps only JXL assets known to be lossless, which means those with JPEG reconstruction data. `jxlinfo` prints "(possibly) lossless" for every file that keeps its original colour profile, lossy modular ones included, so that label counts as unknown (changed in review: lossless pixels used to count too). Unknown files are left out and the list says how many. Classification: Range request for the first 64 KB of the original through the owner's key, then `jxlinfo` on the partial file, piped in so no scratch file is needed. If 64 KB isn't enough, the builder may grow the range or fall back to the full file. Results are cached in SQLite keyed by asset id plus checksum or size, so a replaced file is classified again. An unknown result is cached too once the reads worked, so a file `jxlinfo` can't classify isn't downloaded again on every scan.

### Format filter

- `/api/assets` returns `formats`, a map of format to count over the result before the format filter (`{"TIFF": 212, "DNG": 40}`). A format is the uppercased extension of `originalFileName`, with `JPEG`, `JPE` and `JFIF` folded into `JPG`.
- Repeated `format` params filter the list. The media grid filter bar shows a row of toggle buttons, one per format with its count, for photo media.

### Encoding pipeline

- JPEG input with no resolution cap hit keeps the direct paths: `--lossless_jpeg=1` at distance 0, and cjxl straight from the JPEG at a lossy distance. cjxl already carries the JPEG's Exif and orientation into the JXL, so a PNG step would add work and gain nothing. At a lossy distance it drops the XMP, so the job passes the XMP packet in with `-x xmp=`. JPEG XL has no place for IPTC, so an IPTC caption doesn't survive a lossy conversion.
- JPEG to JPEG copies the EXIF, XMP and IPTC segments byte for byte into the new file and reads them back; the job fails when they differ. Released versions copied only the EXIF. exiftool isn't needed for it, so installs without exiftool keep working.
- The format comes from the file header, not the extension. A GIF named `.png` is skipped, and an animated PNG named `.jpg` gets the PNG checks. A RAW extension stands unless the header names another photo format, since most RAW files are TIFFs inside. A header that matches nothing is skipped as "unsupported contents".
- Every other photo job decodes to a PNG intermediate at the source's bit depth first:
  - ffmpeg for JPEG, PNG, TIFF and WebP only.
  - Before decoding, sources that ffmpeg or djxl would cut down to one image are skipped: animated PNG, WebP and JPEG XL (skip reason "animated"; PNG chunks are walked up to the first `IDAT`, since text chunks can hide or push back `acTL`), TIFFs with more than one full-size page ("multi-page"; reduced-resolution thumbnail pages don't count), and TIFFs whose first image is a thumbnail ("thumbnail first", for example a DNG named `.tif`), because ffmpeg decodes only the first.
  - djxl for JXL
  - `dcraw_emu` for RAW (still behind the existing "compress RAW" opt-in), with `sips` as the fallback when `dcraw_emu` is missing
- Every decoder writes upright pixels. djxl and `dcraw_emu` rotate on their own; for ffmpeg the EXIF orientation is turned into a transpose or flip filter. Orientation is then reset to 1 on the output. Leaving the pixels as stored and keeping Orientation 6 does not work for JPEG XL: cjxl doesn't copy Exif orientation into the codestream, and JXL decoders follow the codestream, so the photo would show sideways.
- The intermediate is then encoded with cjxl at the chosen distance (0 means lossless pixels), or with the existing JPEG target-savings search. cjxl gets `--container=1` on this path, because exiftool won't add metadata to a bare JXL codestream.
- A transparent source going to JPEG fails the job, since JPEG would drop the alpha. The check reads the actual alpha values of the decoded pixels at their own bit depth, so palette PNGs with tRNS transparency are caught, while an opaque alpha channel (lossless WebP, CMYK JPEG) still converts.
- The new photo setting "Max megapixels" (blank or 0 is off) downscales during decode, keeping the aspect ratio, and only when the source is larger.
- After encoding, `exiftool -tagsFromFile` copies metadata from the original, resets Orientation to 1 and updates the dimension tags that exist to the real output size. exiftool's exit code isn't trusted: the capture date and GPS position are read back, each compared within one tag group (EXIF against EXIF, XMP only when the source has no EXIF value, since an XMP date can carry a time zone), and the job errors if either didn't survive. A metadata read that fails or times out fails the job too, rather than counting as "no tags". If exiftool is missing or fails, the job errors and nothing is replaced. JXL files made with `--lossless_jpeg=1` keep their Exif Brotli-compressed, and exiftool reads that only with the `IO::Uncompress::Brotli` Perl module; when the module is missing the job errors rather than copying nothing.
- The upload filename takes the output extension whenever the format changes.
- The existing min-savings check still applies, so a result that isn't smaller is skipped. That already covers "replace only if smaller", so no new setting.
- The job's disk reservation counts the decoded PNG: width × height × 6 bytes, doubled for RAW and JXL whose decoder writes its own copy first, or 30 times the file size when the dimensions are unknown. The JPEG XL review preview counts 8 bytes per pixel (16-bit RGBA).
- The job records which path it took (`pixel_path`), so the review says "Lossless JPEG reconstruction" only for a JPEG repacked without decoding.

### JPEG chroma

- Added after the owner read Jake Archibald's article comparing JPEG XL and AVIF: JPEG output used to force 4:2:0, which halves the colour resolution of 4:4:4 sources.
- New photo setting "JPEG chroma": "Match source" (default), "4:4:4 (full colour)" or "4:2:0 (smaller)". Backend param `photo_jpeg_chroma`: `source`, `444` or `420`.
- Match source never downgrades. A JPEG source keeps its 4:2:0, 4:2:2 or 4:4:4. Anything without subsampling (RGB, 16-bit, CMYK, TIFF, PNG, RAW) gets 4:4:4. Grayscale gets 4:2:0, since it has no colour to lose and mjpeg has no gray mode.
- The original is probed, not the PNG intermediate, which is always RGB.
- JPEG XL needs no option: lossless JPEG transcoding keeps the original's subsampling, and lossy cjxl doesn't subsample.

### Live Photo stills

Changed while building, after a Google motion photo (`MVIMG_*.jpg`, a JPEG with an MP4 appended) failed to convert with `Tail data too large`. Testing also showed an older bug: `do_replace` uploads a new asset and runs copyAsset, which doesn't carry `livePhotoVideoId`, so replacing any linked still turned it into a plain photo.

- A Photos tab job on a still with `livePhotoVideoId` follows the `motion_action` setting. Remove: the new photo isn't linked, and the motion video is trashed after the old still. Recompress or Keep: the new photo is linked to the existing motion video before the old still is trashed. (Recompress later also re-encodes the video; see below.)
- The old still's link is never cleared. Immich v3.4.2 refuses to unlink a clip it extracted from a motion photo (`onBeforeUnlink`, "Cannot unlink Android motion photos"), and unlinking any other clip puts it back on the timeline. Two stills may share one clip, and emptying the trash only deletes a clip no other asset links.
- If linking fails, the job errors and the old still is not trashed. The job remembers the link it was prepared with, "no link" included, and reads it again at replace time. If the read fails or the link changed, nothing is uploaded, unlinked or trashed. The Live Photos tab runs the same check.
- A photo job claims the linked clip in the scheduler for every motion setting, from admission until the review is confirmed or discarded, so no other job can encode or trash it meanwhile.
- Before encoding, an embedded clip is cut off into a separate work file, so the backup keeps the full original. Only two layouts are trusted, the same ones Immich reads: `MicroVideoOffset`, or a Container directory holding exactly a Primary and a MotionPhoto item with no padding. Either way the cut must fall right after the JPEG end marker and right before an MP4 `ftyp` box. Anything else (a Samsung trailer) is skipped as "unknown motion layout"; a gain map item makes it an Ultra HDR photo, skipped below.
- The MicroVideo, MotionPhoto and Container tags are removed from the cut still before encoding, not from the output, so the lossless JPEG XL repack reproduces the cleaned still exactly. Only a JPEG can be cleared of motion tags by scanning its bytes, since other formats can compress their tags (a repacked JPEG XL does), so for those exiftool always reads the source. The output of every conversion that went through pixels or had a clip is checked for leftover motion tags: if Immich found them on the new asset, it would extract a "clip" from the wrong bytes and delete the linked video.
- A still with an embedded clip but no linked video (Immich never extracted it) is only cut with Remove; Recompress and Keep skip it as "motion not extracted", since cutting would lose the only copy.
- Savings and min-savings are measured against the cut still, not the downloaded file.
- The review card and the job log say what happens to the motion: "Motion video kept (relinked)", "Motion video removed (setting: Remove)" or "Embedded motion clip removed (setting: Remove)".

Immich v3.4.2 source behind these choices:

- Setting a link only checks the clip is a video and hides it. Clearing a link throws for clips under the encoded-video folder, then gives the clip the still's visibility: [asset.service.ts update](https://github.com/immich-app/immich/blob/v3.4.2/server/src/services/asset.service.ts#L86-L125), [asset.util.ts](https://github.com/immich-app/immich/blob/v3.4.2/server/src/utils/asset.util.ts#L145-L187), [storage.core.ts](https://github.com/immich-app/immich/blob/v3.4.2/server/src/cores/storage.core.ts#L148-L150).
- Trashing marks only the given ids, and emptying the trash deletes a linked clip only when no other asset links it: [deleteAll](https://github.com/immich-app/immich/blob/v3.4.2/server/src/services/asset.service.ts#L374-L385), [handleAssetDeletion](https://github.com/immich-app/immich/blob/v3.4.2/server/src/services/asset.service.ts#L344-L351). `livePhotoVideoId` has no unique index: [asset.table.ts](https://github.com/immich-app/immich/blob/v3.4.2/server/src/schema/tables/asset.table.ts#L102-L103).
- copyAsset carries albums, favourite, shared links, stack and sidecar, but not the link: [copy](https://github.com/immich-app/immich/blob/v3.4.2/server/src/services/asset.service.ts#L189-L235).
- Any MicroVideo or MotionPhoto tag makes metadata extraction pull a clip out of the file and replace the linked one: [metadata.service.ts](https://github.com/immich-app/immich/blob/v3.4.2/server/src/services/metadata.service.ts#L669-L678), [L790-806](https://github.com/immich-app/immich/blob/v3.4.2/server/src/services/metadata.service.ts#L790-L806).

Not verified on a live server: Apple Live Photos (a JPEG still with a separate MOV) under Remove. `linkLivePhotos` matches on the ContentIdentifier the new still inherits ([L175-204](https://github.com/immich-app/immich/blob/v3.4.2/server/src/services/metadata.service.ts#L175-L204)), and its query doesn't appear to exclude trashed videos, so Immich may link the new still to the trashed clip.

### Recompressing a Live Photo's video from the Photos tab

Changed while building: with motion setting Recompress, a Photos tab job used to convert the still and relink the existing clip untouched, though the setting's label promises a smaller video.

- The photo job now also downloads the linked video and encodes it with the Video settings, with the same code the Live Photos tab uses. Admission claims the video and reserves disk for its download, encode and backup. Cancelling during either encode replaces nothing.
- Each part is checked against Min. Savings on its own, so a video that grows never rides along with a well-compressed still:
  - both pass: upload the new still and the new clip (hidden), link the new still to the new clip, then trash the old still and the old clip;
  - only the still passes: link the new still to the existing clip, as before;
  - only the video passes: repoint the old still to the new clip and trash the old one, as the Live Photos tab does;
  - neither passes: skipped, with both reasons in the log.
- Repointing the old still is allowed by Immich v3.4.2: `PUT /api/assets/:id` with a new `livePhotoVideoId` runs only the link hook; the unlink guard ("Cannot unlink Android motion photos") runs only when the link is set to null ([asset.service.ts L93-L101](https://github.com/immich-app/immich/blob/v3.4.2/server/src/services/asset.service.ts#L93-L101), [asset.util.ts L145-L179](https://github.com/immich-app/immich/blob/v3.4.2/server/src/utils/asset.util.ts#L145-L179)).
- Nothing is trashed before every upload and link has succeeded. If the link fails, the new uploads go to the trash and the old still and clip stay; an upload that can't be trashed is named in the error. When only the video is replaced, the link is read once more first: a request that timed out may have been applied, and then the new clip must not be trashed. The confirm step replaces exactly the parts the review card showed, and stops if the still's link changed since the review.
- The review card and the full preview play the recompressed video (`/api/preview/<id>?part=motion`). They show the still and the video, or "Kept, not smaller" for the part that stays, and its saved bytes count only the parts that will be replaced.

### Ultra HDR photos

Changed while building, after a sample of the owner's Pixel `*.MP.jpg` files showed Container directories of `[Primary, GainMap, MotionPhoto]` (16 of 30), `[Primary, GainMap]` (12) and `[Primary, MotionPhoto]` (2). Before this, a gain map with a clip skipped as an unknown motion layout, and a gain map alone converted: the lossless repack kept the gain map only as reconstruction data, so Immich showed the JXL in SDR, and the other paths dropped it for good.

- Every photo with a gain map is skipped with reason "Ultra HDR", after download and before any encode, on every output path, motion variant included. There is no setting to convert them anyway.
- Why: no tool in the image carries a gain map into JPEG XL, and dropping it would quietly turn an HDR photo into an SDR one. AVIF output through `avifgainmaputil convert` (libavif 1.2.1 in Debian 13) could keep the gain map, in a later PR.
- Detection reads the bytes, so it needs no exiftool and doesn't rely on the file name: the `hdrgm` XMP namespace, a Container `GainMap` item, or the ISO 21496-1 signature of an MPF gain map image. A JPEG XL packed from a JPEG has its tags compressed, so `djxl` restores the JPEG first and that is searched. `djxl` exits 0 even when it can't restore the JPEG and writes pixels instead, so its output has to say "Reconstructed to JPEG"; otherwise the photo is skipped as "unreadable". A JPEG XL `jhgm` gain map box counts too. Immich's asset data doesn't say whether a photo has a gain map, so there is no check before download.

### Review bench

- 10 reviews per page with prev/next. "Replace all (N)" and the total saved bytes still cover every review, and the button is enabled only once every pending card has been on a page the user opened. A new review resets that, and takes back a first click. When the last review on a page is resolved, the page clamps back into range.

### Docker image

- Adds `libimage-exiftool-perl`, `libio-compress-brotli-perl` and `libraw-bin`, in the Dockerfile and the CI apt line.

## Constraints

- Run all builds, dependency installs and tests in podman, never on the host.
- One branch off `origin/development`, one Conventional Commit per feature, PR into `development`.

## Left to the builder

- Exact UI layout of the new inputs, following the existing dialog and filter bar patterns.
- The SQLite table shape for the JXL cache.
- Whether `jxlinfo` reads a 64 KB prefix reliably. If not, take the smallest fix that does, and report it.
- Whether Debian's `dcraw_emu` decodes CR2 and DNG samples. If not, report it before building more on it.
