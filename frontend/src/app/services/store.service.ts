import { computed, effect, Injectable, signal } from '@angular/core';
import {
  Capabilities, CaptureDateFilter, MetadataFilter, emptyMetadataFilter, EncoderInfo, JobPublic, JobStatus, KeyOwner, MediaType, ProcessedEntry,
  Settings, SortField, SortOrder, SseJobUpdate, User, VideoSummary, JobsResponse,
} from '../models/api.models';
import { rfEquivalent } from '../utils/quality-scale';
import { cleanTagName, DEFAULT_TAG_NAME } from '../utils/tag-name';
import { BUSY, DONE, SUCCEEDED, TERMINAL, WAITING } from '../utils/job-status';

const LS_BROWSE = 'immich_browse';
const LS_PROCESSED = 'immich_processed';
const LS_SETTINGS = 'immich_settings';
const PER_PAGE_OPTIONS = [10, 25, 50, 100] as const;
/** Must match backend.config.MAX_PER_PAGE. */
export const MAX_PER_PAGE = 100_000;

function browserTimezone(): string {
  return Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC';
}

/**
 * The "still working" ladder shown under the loading meter, as
 * [milliseconds waited, what to say]. A scan of a large library runs for
 * minutes, so the line keeps changing long past the first few seconds, and it
 * says something true at each step rather than repeating one word. The last
 * entries stop reassuring and start telling you what to check.
 */
const LOADING_HINTS: ReadonlyArray<readonly [number, string]> = [
  [4_000, 'This takes a bit longer…'],
  [8_000, 'Scanning will soon be completed…'],
  [12_000, 'Request is still pending…'],
  [17_000, 'Immich pages through assets a thousand at a time…'],
  [23_000, 'Still reading the library…'],
  [30_000, 'Large libraries take a while to page through…'],
  [38_000, 'Still waiting on Immich…'],
  [48_000, 'Nothing has failed. The scan is just long…'],
  [60_000, 'A minute in. That is normal for a big library…'],
  [80_000, 'Still going…'],
  [100_000, 'This is longer than usual. Worth checking the server is reachable…'],
  [130_000, 'Over two minutes. If the endpoint or key is wrong, this is where it shows…'],
];


const PRESET_SAVINGS_MULT: Record<string, number> = {
  ultrafast: 0.62, superfast: 0.70, veryfast: 0.80, faster: 0.90,
  fast: 0.95, medium: 1.0, slow: 1.05, slower: 1.08, veryslow: 1.10,
};
const PRESET_REALTIME: Record<string, number> = {
  ultrafast: 0.15, superfast: 0.22, veryfast: 0.35, faster: 0.55,
  fast: 0.8, medium: 1.3, slow: 2.6, slower: 4.2, veryslow: 7.5,
};

@Injectable({ providedIn: 'root' })
export class StoreService {
  // --- media list ---
  readonly videos = signal<VideoSummary[]>([]);
  readonly total = signal(0);
  readonly totalSize = signal(0);
  readonly totalPotential = signal(0);
  readonly page = signal(1);
  readonly perPage = signal<number>(100);
  readonly sort = signal<SortField>('size');
  readonly order = signal<SortOrder>('desc');
  readonly codec = signal('');
  readonly userFilter = signal('');
  readonly search = signal('');
  readonly loaded = signal(false);
  readonly loadError = signal<string | null>(null);
  /** True while a Select Media asset load is in flight (drives the loading dialog). */
  readonly loading = signal(false);
  /** Escalating reassurance text shown when a fetch runs long ('' = none). */
  readonly loadingHint = signal('');
  private loadingHintTimers: ReturnType<typeof setTimeout>[] = [];

  // --- media type / thresholds ---
  readonly media = signal<MediaType>('video');
  readonly videoMinGb = signal(0.5);
  readonly photoMinMb = signal(10);
  /** Blank bounds are open. The size range also applies to Live Photo motion clips. */
  readonly photoMaxMb = signal<number | null>(null);
  readonly photoMinMp = signal<number | null>(null);
  readonly photoMaxMp = signal<number | null>(null);
  readonly jxlLosslessOnly = signal(false);
  /** Formats chosen in the grid filter bar, and the counts the last scan returned. */
  readonly formatFilter = signal<string[]>([]);
  readonly formats = signal<Record<string, number>>({});
  readonly jxlUnchecked = signal(0);
  readonly scannedAt = signal<string | null>(null);
  /** Dates entered in this IANA timezone describe whole calendar days. */
  readonly metadata = signal<MetadataFilter>(emptyMetadataFilter());
  readonly metadataDescription = computed(() => {
    const m = this.metadata();
    const people = (ids: string[], state: string) =>
      ids.length ? `${ids.length} ${ids.length === 1 ? 'person' : 'people'} ${state}` : '';
    return [m.albumId ? 'Album selected' : '',
      people(m.personIds, 'selected'), people(m.excludedPersonIds, 'excluded'),
      m.city, m.state, m.country,
      this.excludedTag() ? `Without tag "${this.excludedTag()}"` : ''].filter(Boolean).join(' · ');
  });
  /** Name of the tag the browse list leaves out, '' when that filter is off. */
  readonly excludedTag = computed(() => this.metadata().excludeTagged ? this.settings().tag_name : '');
  readonly captureDateFrom = signal('');
  readonly captureDateTo = signal('');
  readonly captureTimezone = signal(browserTimezone());

  readonly captureDates = computed<CaptureDateFilter>(() => ({
    dateFrom: this.captureDateFrom(),
    dateTo: this.captureDateTo(),
    timezone: this.captureTimezone(),
  }));

  // --- users ---
  readonly users = signal<User[]>([]);

  // --- API-key owners / library selection (empty selectedKeys = scan all) ---
  readonly keyOwners = signal<KeyOwner[]>([]);
  readonly selectedKeys = signal<number[]>([]);

  // --- immich info ---
  readonly immichUrl = signal('');
  readonly immichVersion = signal('');
  readonly handbrake = signal(false);
  readonly ffprobe = signal(false);
  readonly ffmpeg = signal(false);

  // --- encoder/CPU capabilities (from /api/capabilities) ---
  readonly encoders = signal<EncoderInfo[]>([]);
  readonly cpuCount = signal(1);
  readonly jpegXlAvailable = signal(false);
  readonly rawAvailable = signal(false);
  /** The encoder spec for the current settings, or undefined until caps load. */
  readonly selectedEncoder = computed(() =>
    this.encoders().find(e => e.id === this.settings().encoder));

  // --- queue ---
  readonly jobs = signal<Record<string, JobPublic>>({});
  readonly activeIds = signal<string[]>([]);
  readonly concurrentJobs = signal(1);
  readonly serverSettingsLoaded = signal(false);
  readonly serverSettingsError = signal('');
  private serverSession = '';
  private snapshotRevision = 0;
  readonly savedBytes = signal(0);

  // --- selection ---
  readonly selected = signal<Set<string>>(new Set());

  // --- processed history (localStorage) ---
  readonly processed = signal<Record<string, ProcessedEntry>>({});

  // --- settings ---
  readonly settings = signal<Settings>({
    media: 'video',
    encoder: 'x265',
    quality: 24,
    threads: 0,  // 0 = use all cores; set to the detected max once caps load
    photo_target_savings: 40,
    photo_format: 'jpeg',
    photo_jxl_distance: 0,
    photo_jxl_effort: 7,
    compress_raw: false,
    preset: 'medium',
    resolution: 'original',
    motion_action: 'remove',
    skip_codecs: 'hevc,av1',
    min_savings: 10,
    tag_replaced: false,
    tag_name: DEFAULT_TAG_NAME,
    replace: true,
    confirm: true,
  });

  // --- derived ---
  /**
   * The fixed steps, plus the whole result set when it fits within the API
   * ceiling. Larger libraries get the ceiling as a normal page size instead.
   * The current value is always included after a filter change.
   */
  readonly perPageOptions = computed<number[]>(() => {
    const sizes = new Set<number>(PER_PAGE_OPTIONS);
    const total = this.total();
    if (total > PER_PAGE_OPTIONS[PER_PAGE_OPTIONS.length - 1]) {
      sizes.add(Math.min(total, MAX_PER_PAGE));
    }
    sizes.add(this.perPage());
    return [...sizes].sort((a, b) => a - b);
  });

  readonly effectiveMinMb = computed(() =>
    this.media() === 'video'
      ? Math.round(this.videoMinGb() * 1024)
      : this.photoMinMb()
  );

  readonly selectedVideos = computed(() => {
    const sel = this.selected();
    return this.videos().filter(v => sel.has(v.id));
  });

  readonly selectionBytes = computed(() =>
    this.selectedVideos().reduce((s, v) => s + (v.size || 0), 0)
  );

  readonly estimatedSavingsFraction = computed(() => {
    const s = this.settings();
    if (this.media() === 'motionphoto') return 1;
    if (this.media() === 'image') return s.photo_format === 'jxl' ? null : s.photo_target_savings / 100;
    const anchors: [number, number][] = [
      [18, 0.20], [20, 0.30], [22, 0.38], [24, 0.45],
      [26, 0.52], [28, 0.60], [30, 0.66], [32, 0.72],
    ];
    const q = Math.max(18, Math.min(32, rfEquivalent(s.quality, this.selectedEncoder())));
    let frac = anchors[0][1];
    for (let i = 0; i < anchors.length - 1; i++) {
      const [q1, f1] = anchors[i], [q2, f2] = anchors[i + 1];
      if (q >= q1 && q <= q2) { frac = f1 + (f2 - f1) * ((q - q1) / (q2 - q1)); break; }
      if (q > q2) frac = f2;
    }
    // Software encoders gain efficiency from slower presets; hardware encoders
    // ignore presets and trade a little ratio for speed.
    const mult = this.selectedEncoder()?.hw ? 0.9 : (PRESET_SAVINGS_MULT[s.preset] ?? 1.0);
    return Math.max(0, Math.min(0.95, frac * mult));
  });

  readonly estimatedSavingsBytes = computed(() => {
    const fraction = this.estimatedSavingsFraction();
    return fraction === null ? null : Math.round(this.selectionBytes() * fraction);
  });

  readonly estimatedSeconds = computed(() => {
    const s = this.settings();
    return this.selectedVideos().reduce((sum, v) => {
      if (v.media === 'motionphoto') return sum + 2;  // metadata-only, ~instant
      if (v.media === 'image') return sum + Math.max(1, (v.size / (1024 * 1024)) * 0.15);
      let dur = v.duration || (v.size * 8 / 10e6);
      let res = 1;
      if (v.resolution?.includes('x')) {
        const [w, h] = v.resolution.split('x').map(Number);
        if (w && h) res = Math.min(8, Math.max(0.3, (w * h) / (1920 * 1080)));
      }
      const rt = this.selectedEncoder()?.hw ? 0.15 : (PRESET_REALTIME[s.preset] ?? 1.3);
      return sum + dur * rt * res;
    }, 0);
  });

  readonly queueStats = computed(() => {
    const j = this.jobs();
    const s = { queued: 0, active: 0, review: 0, done: 0, skipped: 0, error: 0 };
    for (const id in j) {
      const st = j[id].status;
      if (WAITING.has(st)) s.queued++;
      else if (BUSY.has(st)) s.active++;
      else if (st === 'review') s.review++;
      else if (SUCCEEDED.has(st)) s.done++;
      else if (st === 'skipped') s.skipped++;
      else if (st === 'error') s.error++;
    }
    return s;
  });

  constructor() {
    this.loadFromStorage();

    // Escalating "still working" messages while a Select Media fetch runs long.
    // Re-runs whenever `loading` flips: starts the timers on true, clears on false.
    effect(() => {
      const loading = this.loading();
      this.loadingHintTimers.forEach(clearTimeout);
      this.loadingHintTimers = [];
      this.loadingHint.set('');
      if (!loading) return;
      for (const [after, text] of LOADING_HINTS) {
        this.loadingHintTimers.push(setTimeout(() => this.loadingHint.set(text), after));
      }
    });
  }

  // --- localStorage ---
  loadFromStorage(): void {
    try {
      const b = JSON.parse(localStorage.getItem(LS_BROWSE) || '{}');
      if (b.media === 'image' || b.media === 'video' || b.media === 'motionphoto') this.media.set(b.media);
      if (Number.isFinite(+b.videoMinGb)) this.videoMinGb.set(+b.videoMinGb);
      if (Number.isFinite(+b.photoMinMb)) this.photoMinMb.set(+b.photoMinMb);
      for (const [key, target] of [['photoMaxMb', this.photoMaxMb], ['photoMinMp', this.photoMinMp],
        ['photoMaxMp', this.photoMaxMp]] as const) {
        if (typeof b[key] === 'number' && Number.isFinite(b[key])) target.set(b[key]);
      }
      if (typeof b.jxlLosslessOnly === 'boolean') this.jxlLosslessOnly.set(b.jxlLosslessOnly);
      if (typeof b.captureDateFrom === 'string') this.captureDateFrom.set(b.captureDateFrom);
      if (typeof b.captureDateTo === 'string') this.captureDateTo.set(b.captureDateTo);
      if (typeof b.captureTimezone === 'string' && b.captureTimezone) {
        this.captureTimezone.set(b.captureTimezone);
      }
      if (b.metadata && typeof b.metadata === 'object') {
        const m = b.metadata;
        const strings = (value: unknown): string[] =>
          Array.isArray(value) ? value.filter(id => typeof id === 'string') : [];
        this.metadata.set({
          albumId: typeof m.albumId === 'string' ? m.albumId : '',
          personIds: strings(m.personIds),
          excludedPersonIds: strings(m.excludedPersonIds),
          city: typeof m.city === 'string' ? m.city : '',
          state: typeof m.state === 'string' ? m.state : '',
          country: typeof m.country === 'string' ? m.country : '',
          excludeTagged: m.excludeTagged === true,
        });
      }
      // Only the fixed steps are restored. A remembered "show everything" size
      // belongs to the library it was chosen for, not to the next session's.
      if ((PER_PAGE_OPTIONS as readonly number[]).includes(+b.perPage)) this.perPage.set(+b.perPage);
      if (Array.isArray(b.selectedKeys)) {
        this.selectedKeys.set(b.selectedKeys.map(Number).filter((n: number) => Number.isInteger(n)));
      }
    } catch { /* ignore */ }
    try {
      this.processed.set(JSON.parse(localStorage.getItem(LS_PROCESSED) || '{}') || {});
    } catch { this.processed.set({}); }
    try {
      const saved = JSON.parse(localStorage.getItem(LS_SETTINGS) || '{}');
      if (saved && typeof saved === 'object') {
        // backup_dir is no longer user-configurable; drop any value persisted by
        // older versions so a stale path can't be sent on enqueue.
        delete saved.backup_dir;
        if (saved.photo_format !== 'jxl') saved.photo_format = 'jpeg';
        if (typeof saved.photo_jxl_distance !== 'number'
          || !Number.isFinite(saved.photo_jxl_distance)
          || saved.photo_jxl_distance < 0 || saved.photo_jxl_distance > 25) {
          saved.photo_jxl_distance = 0;
        }
        if (!Number.isInteger(saved.photo_jxl_effort)
          || saved.photo_jxl_effort < 1 || saved.photo_jxl_effort > 9) {
          saved.photo_jxl_effort = 7;
        }
        saved.tag_replaced = saved.tag_replaced === true;
        saved.tag_name = cleanTagName(saved.tag_name) || DEFAULT_TAG_NAME;
        this.settings.update(s => ({ ...s, ...saved }));
      }
    } catch { /* ignore */ }
  }

  /** A click on a sortable column head. The active column flips direction;
   *  a new column starts the way people usually read it: names A to Z,
   *  everything else largest, longest or newest first. Always back to page 1. */
  toggleSort(field: SortField): void {
    if (this.sort() === field) {
      this.order.set(this.order() === 'asc' ? 'desc' : 'asc');
    } else {
      this.sort.set(field);
      this.order.set(field === 'name' ? 'asc' : 'desc');
    }
    this.page.set(1);
  }

  saveBrowse(): void {
    try {
      localStorage.setItem(LS_BROWSE, JSON.stringify({
        media: this.media(), videoMinGb: this.videoMinGb(),
        photoMinMb: this.photoMinMb(), perPage: this.perPage(),
        photoMaxMb: this.photoMaxMb(), photoMinMp: this.photoMinMp(), photoMaxMp: this.photoMaxMp(),
        jxlLosslessOnly: this.jxlLosslessOnly(),
        selectedKeys: this.selectedKeys(), metadata: this.metadata(),
        captureDateFrom: this.captureDateFrom(), captureDateTo: this.captureDateTo(),
        captureTimezone: this.captureTimezone(),
      }));
    } catch { /* ignore */ }
  }

  saveSettings(): void {
    try {
      localStorage.setItem(LS_SETTINGS, JSON.stringify(this.settings()));
    } catch { /* ignore */ }
  }

  /** Friendly label for an encoder id, from detected capabilities; falls back
   *  to the raw id (e.g. for a historical job whose encoder this build lacks). */
  encoderLabel(id: string): string {
    return this.encoders().find(e => e.id === id)?.label ?? id ?? 'HEVC';
  }

  /** Apply the runtime encoder/CPU capabilities: reconcile persisted settings
   *  with what the running HandBrake build actually supports. */
  applyCapabilities(caps: Capabilities): void {
    const encoders = caps.encoders ?? [];
    const cpu = Math.max(1, caps.cpu_count || 1);
    this.encoders.set(encoders);
    this.cpuCount.set(cpu);
    this.jpegXlAvailable.set(caps.jpeg_xl === true);
    this.rawAvailable.set(caps.raw === true);
    this.settings.update(s => {
      const next = { ...s };
      // Default/clamp the CPU-core count to the detected max (0 = unset → all).
      if (!next.threads || next.threads > cpu) next.threads = cpu;
      // If the persisted encoder isn't available in this build, fall back to the
      // first available one and reset quality to that encoder's default scale.
      if (encoders.length && !encoders.some(e => e.id === next.encoder)) {
        next.encoder = encoders[0].id;
        next.quality = encoders[0].qdefault;
      }
      return next;
    });
    this.saveSettings();
  }

  markProcessed(id: string, job: JobPublic): void {
    this.processed.update(p => ({
      ...p,
      [id]: {
        status: 'done',
        old_size: job.old_size,
        new_size: job.new_size,
        savings: job.savings,
        media: job.media,
        ts: Date.now(),
      },
    }));
    try { localStorage.setItem(LS_PROCESSED, JSON.stringify(this.processed())); } catch { /* ignore */ }
  }

  clearProcessed(): void {
    this.processed.set({});
    try { localStorage.removeItem(LS_PROCESSED); } catch { /* ignore */ }
  }

  // --- job helpers ---
  effectiveStatus(v: VideoSummary): JobStatus {
    const job = this.jobs()[v.id];
    if (job) return job.status;
    if (this.processed()[v.id]) return 'processed';
    return v.status || 'idle';
  }

  isBusy(status: JobStatus): boolean {
    return BUSY.has(status);
  }

  /** True for assets already optimized (done/encoded/processed) — locked from selection. */
  isDone(status: JobStatus): boolean {
    return DONE.has(status);
  }

  isTerminal(status: JobStatus): boolean {
    return TERMINAL.has(status);
  }

  applyJobUpdate(update: SseJobUpdate): void {
    this.acceptServerSession(update.session_id);
    const current = this.jobs()[update.id];
    if (update.revision !== undefined && (
      (current?.revision !== undefined && current.revision >= update.revision)
      || (!current && update.revision <= this.snapshotRevision)
    )) return;
    this.jobs.update(jobs => {
      const existing = jobs[update.id] ?? ({} as JobPublic);
      const updated: JobPublic = {
        ...existing,
        id: update.id,
        status: update.status,
        progress: update.progress,
        revision: update.revision ?? existing.revision,
        log: update.log,
        skip_reason: update.skip_reason ?? null,
        new_size: update.new_size ?? existing.new_size,
        savings: update.savings ?? existing.savings,
      };
      if (update.status === 'done') {
        this.markProcessed(update.id, updated);
      }
      return { ...jobs, [update.id]: updated };
    });

    this.activeIds.update(ids => update.running ?? BUSY.has(update.status)
      ? [...new Set([...ids, update.id])]
      : ids.filter(id => id !== update.id));
  }

  applyJobsSnapshot(data: JobsResponse): void {
    this.acceptServerSession(data.session_id);
    const jobs = { ...data.jobs };
    const active = new Set(data.active_ids ?? (data.active ? [data.active] : []));
    const wasActive = this.activeIds();
    for (const [id, job] of Object.entries(this.jobs())) {
      const incomingRevision = jobs[id]?.revision ?? (jobs[id] ? undefined : data.revision);
      if (job.revision !== undefined && incomingRevision !== undefined && job.revision > incomingRevision) {
        jobs[id] = job;
        if (wasActive.includes(id)) active.add(id);
        else active.delete(id);
      }
    }
    this.snapshotRevision = data.revision ?? this.snapshotRevision;
    this.jobs.set(jobs);
    this.activeIds.set([...active]);
    this.concurrentJobs.set(data.concurrent_jobs ?? 1);
    this.serverSettingsLoaded.set(true);
    this.serverSettingsError.set('');
    this.savedBytes.set(data.stats?.saved_bytes ?? 0);
    for (const [id, job] of Object.entries(data.jobs ?? {})) {
      if (job.status === 'done') this.markProcessed(id, job);
    }
  }

  private acceptServerSession(session?: string): void {
    if (!session) return;
    if (this.serverSession && session !== this.serverSession) {
      this.jobs.set({});
      this.activeIds.set([]);
      this.snapshotRevision = 0;
    }
    this.serverSession = session;
  }

  // --- selection ---
  toggleSelect(id: string): void {
    this.selected.update(s => {
      const n = new Set(s);
      n.has(id) ? n.delete(id) : n.add(id);
      return n;
    });
  }

  selectAll(ids: string[]): void {
    this.selected.update(s => {
      const n = new Set(s);
      for (const id of ids) n.add(id);
      return n;
    });
  }

  clearSelection(): void {
    this.selected.set(new Set());
  }

  /** Merge assets resolved by link/ID into the list (newest first), mark the
   *  list as loaded, and pre-select them so they're ready to enqueue. */
  addResolved(summaries: VideoSummary[]): void {
    if (!summaries.length) return;
    const ids = new Set(summaries.map(s => s.id));
    this.videos.update(list => [...summaries, ...list.filter(v => !ids.has(v.id))]);
    this.loaded.set(true);
    this.total.set(this.videos().length);
    this.selectAll([...ids]);
  }
}

export { BUSY };
