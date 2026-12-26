import { TestBed } from '@angular/core/testing';
import { MAX_PER_PAGE, StoreService } from './store.service';
import { JobPublic, VideoSummary, emptyMetadataFilter } from '../models/api.models';

/** Build a full VideoSummary from a partial, so tests stay readable. */
function vs(partial: Partial<VideoSummary> & { id: string }): VideoSummary {
  return {
    media: 'video', name: partial.id, size: 0, size_human: '', potential: 0,
    duration: 0, duration_human: '', codec: '', resolution: '', bitrate: null,
    date: null, owner_id: '', owner_name: '', is_favorite: false,
    is_archived: false, albums: [], people: [], status: 'idle',
    ...partial,
  };
}

describe('StoreService', () => {
  let store: StoreService;

  beforeEach(() => {
    const saved = new Map<string, string>();
    vi.stubGlobal('localStorage', {
      getItem: (key: string) => saved.get(key) ?? null,
      setItem: (key: string, value: string) => saved.set(key, value),
      removeItem: (key: string) => saved.delete(key),
    });
    TestBed.configureTestingModule({});
    store = TestBed.inject(StoreService);
  });

  afterEach(() => vi.unstubAllGlobals());

  it('is created', () => {
    expect(store).toBeTruthy();
  });

  it('effectiveMinMb converts GB→MB for video and passes MB through for images', () => {
    store.media.set('video');
    store.videoMinGb.set(0.5);
    expect(store.effectiveMinMb()).toBe(512);

    store.media.set('image');
    store.photoMinMb.set(8);
    expect(store.effectiveMinMb()).toBe(8);
  });

  it('names included and excluded people in the active filter', () => {
    store.metadata.set({ ...emptyMetadataFilter(), excludedPersonIds: ['a'] });
    expect(store.metadataDescription()).toBe('1 person excluded');
    store.metadata.set({ ...emptyMetadataFilter(), albumId: 'x', personIds: ['a'], excludedPersonIds: ['b', 'c'], city: 'Graz' });
    expect(store.metadataDescription()).toBe('Album selected · 1 person selected · 2 people excluded · Graz');
  });

  it('restores a filter saved before people could be excluded', () => {
    const { excludedPersonIds, ...old } = { ...emptyMetadataFilter(), personIds: ['a'] };
    localStorage.setItem('immich_browse', JSON.stringify({ metadata: old }));
    store.loadFromStorage();
    expect(store.metadata()).toEqual({ ...old, excludedPersonIds });
  });

  it('limits the large page-size option to the API ceiling', () => {
    store.total.set(MAX_PER_PAGE + 1);
    expect(store.perPageOptions()).toContain(MAX_PER_PAGE);
    expect(store.perPageOptions()).not.toContain(MAX_PER_PAGE + 1);
  });

  it('toggleSort flips the direction of the active column', () => {
    store.page.set(3);
    expect(store.sort()).toBe('size');
    expect(store.order()).toBe('desc');

    store.toggleSort('size');
    expect(store.order()).toBe('asc');
    expect(store.page()).toBe(1);

    store.toggleSort('size');
    expect(store.order()).toBe('desc');
  });

  it('toggleSort starts a new column largest first, or A to Z for names', () => {
    store.toggleSort('date');
    expect(store.sort()).toBe('date');
    expect(store.order()).toBe('desc');

    store.toggleSort('name');
    expect(store.sort()).toBe('name');
    expect(store.order()).toBe('asc');
  });

  it('toggleSelect adds then removes, and selectionBytes tracks selected sizes', () => {
    store.videos.set([vs({ id: 'a', size: 1000 }), vs({ id: 'b', size: 250 })]);

    store.toggleSelect('a');
    expect(store.selected().has('a')).toBe(true);
    expect(store.selectionBytes()).toBe(1000);

    store.toggleSelect('b');
    expect(store.selectionBytes()).toBe(1250);

    store.toggleSelect('a');
    expect(store.selected().has('a')).toBe(false);
    expect(store.selectionBytes()).toBe(250);
  });

  it('queueStats counts jobs by status bucket', () => {
    const jobs: Record<string, JobPublic> = {
      a: { status: 'queued' } as JobPublic,
      b: { status: 'encoding' } as JobPublic,   // BUSY -> active
      c: { status: 'review' } as JobPublic,
      d: { status: 'done' } as JobPublic,
      e: { status: 'encoded' } as JobPublic,    // counts as done
      f: { status: 'skipped' } as JobPublic,
      g: { status: 'error' } as JobPublic,
    };
    store.jobs.set(jobs);
    const s = store.queueStats();
    expect(s).toEqual({ queued: 1, active: 1, review: 1, done: 2, skipped: 1, error: 1 });
  });

  it('estimatedSavingsFraction uses photo_target_savings for image media', () => {
    store.media.set('image');
    store.settings.update(s => ({ ...s, photo_target_savings: 40 }));
    expect(store.estimatedSavingsFraction()).toBeCloseTo(0.4, 5);
  });

  it('estimates video savings on the selected encoder\'s own quality scale', () => {
    const base = { label: '', hw: false, cores: false };
    store.encoders.set([
      { ...base, id: 'x265', qmin: 18, qmax: 32, qdefault: 24, qbetter: 'low', qterm: 'RF', qbands: [20, 23, 26, 29] },
      { ...base, id: 'vaapi_av1', qmin: 60, qmax: 160, qdefault: 110, qbetter: 'low', qterm: 'QP', qbands: [80, 92, 104, 116] },
    ]);
    store.settings.update(s => ({ ...s, encoder: 'x265', quality: 26, preset: 'medium' }));
    const rf26 = store.estimatedSavingsFraction()!;
    store.settings.update(s => ({ ...s, encoder: 'vaapi_av1', quality: 104 }));
    expect(store.estimatedSavingsFraction()).toBeCloseTo(rf26, 5);
    store.settings.update(s => ({ ...s, quality: 70 }));
    expect(store.estimatedSavingsFraction()!).toBeLessThan(rf26);
  });

  it('does not promise target savings for either JPEG XL mode', () => {
    store.media.set('image');
    store.settings.update(s => ({ ...s, photo_format: 'jxl', photo_target_savings: 90 }));
    expect(store.estimatedSavingsFraction()).toBeNull();
    expect(store.estimatedSavingsBytes()).toBeNull();
    store.settings.update(s => ({ ...s, photo_jxl_distance: 1.5 }));
    expect(store.estimatedSavingsFraction()).toBeNull();
    expect(store.estimatedSavingsBytes()).toBeNull();
  });

  it('persists fractional JPEG XL distance', () => {
    store.settings.update(s => ({ ...s, photo_format: 'jxl', photo_jxl_distance: 1.5 }));
    store.saveSettings();
    store.settings.update(s => ({ ...s, photo_jxl_distance: 0 }));
    store.loadFromStorage();
    expect(store.settings().photo_jxl_distance).toBe(1.5);
  });

  it('uses lossless distance for older or invalid saved settings', () => {
    for (const value of [undefined, null, -1, 26, '1', true]) {
      localStorage.setItem('immich_settings', JSON.stringify({
        photo_format: 'jxl', photo_jxl_distance: value,
      }));
      store.loadFromStorage();
      expect(store.settings().photo_format).toBe('jxl');
      expect(store.settings().photo_jxl_distance).toBe(0);
    }
  });

  it('persists JPEG XL effort', () => {
    store.settings.update(s => ({ ...s, photo_jxl_effort: 9 }));
    store.saveSettings();
    store.settings.update(s => ({ ...s, photo_jxl_effort: 7 }));
    store.loadFromStorage();
    expect(store.settings().photo_jxl_effort).toBe(9);
  });

  it('uses effort 7 for older or invalid saved settings and keeps the rest', () => {
    for (const value of [undefined, null, 0, 10, 7.5, '9', true]) {
      localStorage.setItem('immich_settings', JSON.stringify({
        photo_format: 'jxl', photo_jxl_distance: 1.5, quality: 28, min_savings: 25,
        photo_jxl_effort: value,
      }));
      store.loadFromStorage();
      expect(store.settings()).toMatchObject({
        photo_format: 'jxl', photo_jxl_distance: 1.5, quality: 28, min_savings: 25,
        photo_jxl_effort: 7,
      });
    }
  });

  it('does not tag by default, also with settings saved by older versions', () => {
    expect(store.settings()).toMatchObject({ tag_replaced: false, tag_name: 'Recompressed' });
    for (const saved of [{ quality: 28 }, { tag_replaced: 'yes', tag_name: ' ' }, { tag_name: 5 }]) {
      localStorage.setItem('immich_settings', JSON.stringify(saved));
      store.loadFromStorage();
      expect(store.settings()).toMatchObject({ tag_replaced: false, tag_name: 'Recompressed' });
    }
    store.settings.update(s => ({ ...s, tag_replaced: true, tag_name: 'Media/Small' }));
    store.saveSettings();
    store.settings.update(s => ({ ...s, tag_replaced: false, tag_name: 'x' }));
    store.loadFromStorage();
    expect(store.settings()).toMatchObject({ tag_replaced: true, tag_name: 'Media/Small' });
  });

  it('names the left-out tag in the filter description and follows the setting', () => {
    expect(store.excludedTag()).toBe('');
    expect(store.metadataDescription()).toBe('');
    store.metadata.update(m => ({ ...m, city: 'Vienna', excludeTagged: true }));
    expect(store.excludedTag()).toBe('Recompressed');
    expect(store.metadataDescription()).toBe('Vienna · Without tag "Recompressed"');
    store.settings.update(s => ({ ...s, tag_name: 'Small' }));
    expect(store.excludedTag()).toBe('Small');
  });

  it('keeps JPEG as the default and exposes JPEG XL tool availability', () => {
    expect(store.settings().photo_format).toBe('jpeg');
    store.applyCapabilities({ encoders: [], cpu_count: 2, jpeg_xl: true });
    expect(store.jpegXlAvailable()).toBe(true);
    store.applyCapabilities({ encoders: [], cpu_count: 2, jpeg_xl: false });
    expect(store.jpegXlAvailable()).toBe(false);
  });

  it('applyJobUpdate stores the job and tracks all active ids', () => {
    store.applyJobUpdate({
      id: 'x', status: 'encoding', progress: 0.5, log: 'working',
      new_size: null, savings: null,
    });
    expect(store.jobs()['x'].status).toBe('encoding');
    expect(store.activeIds()).toEqual(['x']);

    // A terminal update for the active job clears the active id.
    store.applyJobUpdate({
      id: 'x', status: 'done', progress: 1, log: 'done',
      new_size: 500, savings: 0.5,
    });
    expect(store.activeIds()).toEqual([]);
    expect(store.processed()['x']).toBeTruthy();
  });

  it('keeps concurrent activity independent across interleaved updates and snapshots', () => {
    const update = { progress: 50, log: '', new_size: null, savings: null };
    store.applyJobUpdate({ ...update, id: 'a', status: 'encoding', running: true });
    store.applyJobUpdate({ ...update, id: 'b', status: 'downloading', running: true });
    store.applyJobUpdate({ ...update, id: 'a', status: 'review', running: false });
    expect(store.activeIds()).toEqual(['b']);
    store.applyJobsSnapshot({ active: 'b', active_ids: ['b', 'c'], concurrent_jobs: 4,
      queue: [], stats: { queued: 0, active: 2, review: 0, done: 0, skipped: 0, error: 0, saved_bytes: 0 }, jobs: store.jobs(),
    });
    expect(store.activeIds()).toEqual(['b', 'c']);
    expect(store.concurrentJobs()).toBe(4);
    expect(store.serverSettingsLoaded()).toBe(true);
    store.applyJobUpdate({ ...update, id: 'b', status: 'done', running: false });
    expect(store.activeIds()).toEqual(['c']);
  });

  it('does not overwrite newer live progress or activity with an older snapshot', () => {
    const update = { log: '', new_size: null, savings: null, session_id: 'server' };
    store.applyJobUpdate({ ...update, id: 'a', status: 'encoding', progress: 70, revision: 20, running: true });
    store.applyJobUpdate({ ...update, id: 'b', status: 'downloading', progress: 40, revision: 21, running: true });
    store.applyJobsSnapshot({ active: 'a', active_ids: ['a'], concurrent_jobs: 3, revision: 15,
      session_id: 'server', queue: [], stats: { queued: 0, active: 1, review: 0, done: 0, skipped: 0, error: 0, saved_bytes: 0 },
      jobs: { a: { ...store.jobs()['a'], progress: 10, revision: 14 } },
    });
    expect(store.jobs()['a'].progress).toBe(70);
    expect(store.jobs()['b'].progress).toBe(40);
    expect(store.activeIds()).toEqual(['a', 'b']);
    store.applyJobUpdate({ ...update, id: 'a', status: 'downloading', progress: 5, revision: 13, running: false });
    expect(store.jobs()['a'].progress).toBe(70);
    expect(store.activeIds()).toEqual(['a', 'b']);
  });

  it('ignores late events for cleared jobs and accepts fresh revisions after a server restart', () => {
    const snapshot = { active: null, active_ids: [], concurrent_jobs: 1, revision: 30,
      session_id: 'old', queue: [], jobs: {},
      stats: { queued: 0, active: 0, review: 0, done: 0, skipped: 0, error: 0, saved_bytes: 0 },
    };
    store.applyJobsSnapshot(snapshot);
    store.applyJobUpdate({ id: 'a', status: 'done', progress: 100, log: '', new_size: 50, savings: 50, revision: 20, session_id: 'old' });
    expect(store.jobs()['a']).toBeUndefined();
    store.applyJobsSnapshot({ ...snapshot, session_id: 'new', revision: 1 });
    store.applyJobUpdate({ id: 'a', status: 'encoding', progress: 5, log: '', new_size: null, savings: null, revision: 2, session_id: 'new', running: true });
    expect(store.jobs()['a'].progress).toBe(5);
    expect(store.activeIds()).toEqual(['a']);
  });

  it('effectiveStatus prefers a live job, then processed history, then the asset status', () => {
    const v = vs({ id: 'a', status: 'idle' });
    expect(store.effectiveStatus(v)).toBe('idle');

    store.markProcessed('a', { status: 'done' } as JobPublic);
    expect(store.effectiveStatus(v)).toBe('processed');

    store.jobs.set({ a: { status: 'encoding' } as JobPublic });
    expect(store.effectiveStatus(v)).toBe('encoding');
  });
});
