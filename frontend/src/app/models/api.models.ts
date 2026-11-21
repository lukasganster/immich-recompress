export type JobStatus =
  | 'idle' | 'queued' | 'queued_replace' | 'preparing' | 'downloading' | 'encoding' | 'replacing'
  | 'review' | 'done' | 'downloaded' | 'encoded' | 'skipped'
  | 'error' | 'cancelled' | 'discarded' | 'processed';

export type MediaType = 'video' | 'image' | 'motionphoto';
export type PhotoFormat = 'jpeg' | 'jxl';
export type JpegChroma = 'source' | '444' | '420';
export type SortField = 'size' | 'savings' | 'date' | 'name' | 'duration' | 'bitrate';
export type SortOrder = 'asc' | 'desc';

export interface CaptureDateFilter {
  dateFrom: string;
  dateTo: string;
  timezone: string;
}

export interface MetadataFilter {
  albumId: string;
  personIds: string[];
  /** Assets with any of these people are left out. Never overlaps `personIds`. */
  excludedPersonIds: string[];
  city: string;
  state: string;
  country: string;
  /** Leave out assets with the tag from the compression settings. */
  excludeTagged: boolean;
}

export interface BrowseOption {
  id: string;
  name: string;
  owner_id: string;
  key_indices: number[];
}

export function emptyMetadataFilter(): MetadataFilter {
  return {
    albumId: '', personIds: [], excludedPersonIds: [], city: '', state: '', country: '', excludeTagged: false,
  };
}

export interface VideoSummary {
  id: string;
  media: MediaType;
  name: string;
  size: number;
  size_human: string;
  potential: number;
  duration: number;
  duration_human: string;
  codec: string;
  resolution: string;
  /** Photo width times height in millions, or null when Immich has no dimensions. */
  megapixels?: number | null;
  /** Uppercased file extension, with JPEG spellings folded into JPG. */
  format?: string;
  bitrate: number | null;
  date: string | null;
  owner_id: string;
  owner_name: string;
  is_favorite: boolean;
  is_archived: boolean;
  albums: { id: string; name: string }[];
  people: string[];
  status: JobStatus;
}

export interface VideoDetail {
  id: string;
  name: string;
  original_path: string;
  mime_type: string;
  checksum: string;
  size: number;
  size_human: string;
  duration: number;
  duration_human: string;
  exif: {
    codec: string;
    resolution: string;
    width: number | null;
    height: number | null;
    bitrate: number | null;
    fps: number | null;
    make: string | null;
    model: string | null;
    lens: string | null;
    lat: number | null;
    lon: number | null;
    city: string | null;
    country: string | null;
    orientation: string | null;
  };
  owner: { id: string; name: string; email: string };
  albums: { id: string; name: string }[];
  people: { id: string; name: string }[];
  tags: string[];
  is_favorite: boolean;
  is_archived: boolean;
  is_trashed: boolean;
  created_at: string | null;
  updated_at: string | null;
  job_status: { status: JobStatus; progress: number; log: string };
}

export interface JobPublic {
  id: string;
  revision?: number;
  name: string;
  size: number | null;
  status: JobStatus;
  progress: number;
  log: string;
  /** Short reason shown beside "skipped", e.g. "HEVC"; the log has the full sentence. */
  skip_reason: string | null;
  codec: string | null;
  new_codec: string | null;
  new_id: string | null;
  old_size: number | null;
  new_size: number | null;
  savings: number | null;
  savings_human: string | null;
  confirm: boolean;
  media: MediaType;
  encoder: string;
  quality: number;
  threads: number | null;
  photo_target_savings: number;
  photo_format: PhotoFormat;
  photo_jxl_distance: number;
  photo_jxl_effort: number;
  /** True when the photo was decoded and re-encoded from pixels, not repacked. */
  pixel_path?: boolean | null;
  /** What replacing a still does to its motion video, when it has one. */
  motion_note?: string | null;
  /** The still didn't save enough; only its recompressed motion video is replaced. */
  still_kept?: boolean;
  /** Sizes of the recompressed motion video, when it will be replaced too. */
  video_old_size?: number | null;
  video_new_size?: number | null;
  compress_raw: boolean;
  preset: string;
  resolution: string;
  motion_action: string;
  skip_codecs: string;
  min_savings: number;
  replace: boolean;
  download_only: boolean;
  backup_dir: string;
  started_at: string | null;
}

/** GET/PUT /api/settings: server-wide settings shared by all browser sessions. */
export interface ServerSettings {
  concurrent_jobs: number;
}

export interface JobsResponse {
  active: string | null;
  active_ids: string[];
  concurrent_jobs: number;
  revision?: number;
  session_id?: string;
  queue: string[];
  stats: {
    queued: number;
    active: number;
    review: number;
    done: number;
    skipped: number;
    error: number;
    saved_bytes: number;
  };
  jobs: Record<string, JobPublic>;
}

export interface VideosResponse {
  total: number;
  total_size: number;
  total_potential: number;
  page: number;
  per_page: number;
  assets: VideoSummary[];
  /** Count per format over the result before the format filter. */
  formats?: Record<string, number>;
  /** With the lossless filter on: JPEG XL files that couldn't be read or classified this time. */
  jxl_unchecked?: number;
  /** When the scan behind this list finished. Filters reuse it until a rescan. */
  scanned_at?: string;
  error?: string;
}

export interface StatusResponse {
  ok: boolean;
  msg: string;
  env: { IMMICH_URL: string; api_key_set: boolean };
  handbrake: boolean;
  ffprobe: boolean;
  ffmpeg: boolean;
  immich_version?: string;
}

export interface User {
  id: string;
  name: string;
  email: string;
}

export interface KeyOwner {
  key_idx: number;
  id: string;
  name: string;
  email: string;
  /** Whether the owner has an Immich profile picture. */
  has_avatar?: boolean;
  /** Owner's profileChangedAt, used to bust the cached picture. */
  avatar_version?: string;
}

export interface Settings {
  media: MediaType;
  encoder: string;
  quality: number;
  threads: number;
  photo_target_savings: number;
  photo_format: PhotoFormat;
  photo_jxl_distance: number;
  photo_jxl_effort: number;
  /** Downscale photos above this many megapixels; unset, null or 0 is off. */
  photo_max_mp?: number | null;
  /** Unset means 'source'. */
  photo_jpeg_chroma?: JpegChroma;
  compress_raw: boolean;
  preset: string;
  resolution: string;
  motion_action: string;
  skip_codecs: string;
  min_savings: number;
  /** Put `tag_name` on every replaced video and photo in Immich. */
  tag_replaced: boolean;
  tag_name: string;
  replace: boolean;
  confirm: boolean;
}

/** One encoder the running HandBrake build supports (from /api/capabilities). */
export interface EncoderInfo {
  id: string;
  label: string;
  hw: boolean;
  qmin: number;
  qmax: number;
  qdefault: number;
  /** Quality direction: 'low' = lower is better (RF/CRF), 'high' = higher is better (VideoToolbox). */
  qbetter: 'low' | 'high';
  /** HandBrake's name for the quality scale: RF, CQ, ICQ or QP. */
  qterm: string;
  /** Label cutoffs from best to worst quality (near-lossless, high, balanced, smaller). */
  qbands: number[];
  /** Whether a CPU-core count can be set for this (software) encoder. */
  cores: boolean;
}

export interface Capabilities {
  encoders: EncoderInfo[];
  cpu_count: number;
  jpeg_xl?: boolean;
  /** dcraw_emu or sips is installed, so RAW photos can be decoded. */
  raw?: boolean;
}

export interface ProcessedEntry {
  status: 'done';
  old_size: number | null;
  new_size: number | null;
  savings: number | null;
  media: MediaType;
  ts: number;
}

export interface SseJobUpdate {
  id: string;
  status: JobStatus;
  progress: number;
  log: string;
  skip_reason?: string | null;
  new_size: number | null;
  savings: number | null;
  running?: boolean;
  revision?: number;
  session_id?: string;
}
