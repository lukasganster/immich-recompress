import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { ComponentFixture, TestBed } from '@angular/core/testing';
import { JobPublic } from '../../models/api.models';
import { StoreService } from '../../services/store.service';
import { QueuePanelComponent } from './queue-panel';

const reviewed = (id: string): JobPublic => ({
  id, name: `${id}.dng`, media: 'image', status: 'review', codec: 'dng',
  old_size: 100 * 1024 * 1024, new_size: 40 * 1024 * 1024,
} as JobPublic);

describe('replace all media', () => {
  let fixture: ComponentFixture<QueuePanelComponent>;
  let store: StoreService;
  let http: HttpTestingController;

  const element = (): HTMLElement => fixture.nativeElement;
  const button = (label: string) => [...element().querySelectorAll('button')]
    .find(b => b.textContent!.trim() === label);
  const show = async (...ids: string[]) => {
    store.jobs.set(Object.fromEntries(ids.map(id => [id, reviewed(id)])));
    await fixture.whenStable();
  };

  beforeEach(() => {
    TestBed.configureTestingModule({
      imports: [QueuePanelComponent],
      providers: [provideHttpClient(), provideHttpClientTesting()],
    });
    fixture = TestBed.createComponent(QueuePanelComponent);
    store = TestBed.inject(StoreService);
    http = TestBed.inject(HttpTestingController);
  });

  afterEach(() => http.verify());

  it('stays out of the way for a single review', async () => {
    await show('one');
    expect(element().querySelector('.replace-all')).toBeNull();
  });

  it.each([0, 1.5])('labels JPEG XL reviews with distance %s as .jxl output', async distance => {
    store.jobs.set({ photo: {
      ...reviewed('photo'), name: 'photo.jpg', codec: 'JPEG', new_codec: 'JPEG XL',
      photo_format: 'jxl', photo_jxl_distance: distance,
    } });
    await fixture.whenStable();
    const review = element().querySelector('[aria-label="Awaiting review"]')!;
    expect(review.textContent).toContain('JPEG → JPEG XL · .jxl');
    expect(review.textContent).not.toContain('JPEG → JPEG · .jpg');
    expect(review.querySelector('img[alt="The recompressed image"]')!.getAttribute('src'))
      .toBe('/api/preview/photo');
  });

  it('says what happens to the motion video of a live photo', async () => {
    store.jobs.set({ photo: { ...reviewed('photo'), motion_note: 'Motion video kept (relinked)' } });
    await fixture.whenStable();
    const review = element().querySelector('[aria-label="Awaiting review"]')!;
    expect(review.textContent).toContain('Motion video kept (relinked)');
  });

  it('shows the still and its recompressed video as two parts', async () => {
    const mb = 1024 * 1024;
    store.jobs.set({
      both: { ...reviewed('both'), old_size: 10 * mb, new_size: 6 * mb,
              video_old_size: 8 * mb, video_new_size: 3 * mb },
      video: { ...reviewed('video'), old_size: 10 * mb, new_size: 9.8 * mb, still_kept: true,
               video_old_size: 8 * mb, video_new_size: 3 * mb },
    });
    await fixture.whenStable();
    const text = element().querySelector('[aria-label="Awaiting review"]')!.textContent!;
    expect(text).toContain('8.0 MB → 3.0 MB');
    expect(text).toContain('Kept, not smaller');
    expect(fixture.componentInstance.savedBytes(store.jobs()['both'])).toBe(9 * mb);
    expect(fixture.componentInstance.savedBytes(store.jobs()['video'])).toBe(5 * mb);
    expect(fixture.componentInstance.savedPct(store.jobs()['both'])).toBe(50);
    expect(fixture.componentInstance.savedPct(store.jobs()['video'])).toBe(63);
  });

  it('plays the recompressed motion video, also when the photo is kept', async () => {
    const mb = 1024 * 1024;
    for (const still_kept of [false, true]) {
      store.jobs.set({ photo: { ...reviewed('photo'), still_kept, video_old_size: 8 * mb, video_new_size: 3 * mb } });
      await fixture.whenStable();
      const videos = element().querySelectorAll('video');
      expect(videos).toHaveLength(1);
      expect(videos[0].getAttribute('src')).toBe('/api/preview/photo?part=motion');
      expect(videos[0].controls).toBe(true);
      expect(element().querySelectorAll('img[src="/api/preview/photo"]')).toHaveLength(still_kept ? 0 : 1);
    }
  });

  it('counts the reviews and states what they reclaim together', async () => {
    await show('one', 'two', 'three');
    expect(button('Replace all media (3)')).toBeTruthy();
    expect(element().querySelector('.replace-all')!.textContent).toContain('180.0 MB');
  });

  it('never replaces on the first click', async () => {
    await show('one', 'two');
    button('Replace all media (2)')!.click();
    await fixture.whenStable();
    http.expectNone('/api/confirm-all');
    expect(element().querySelector('.replace-all')!.textContent).toContain('Replace 2 originals in Immich?');
  });

  it('sends the reviews on screen once confirmed, then refreshes', async () => {
    const refreshed = vi.fn();
    fixture.componentInstance.jobsRefresh.subscribe(refreshed);
    await show('one', 'two');
    button('Replace all media (2)')!.click();
    await fixture.whenStable();
    button('Replace 2')!.click();
    const request = http.expectOne('/api/confirm-all');
    expect(request.request.body).toEqual({ ids: ['one', 'two'] });
    request.flush({ confirmed: ['one', 'two'], skipped: [] });
    expect(refreshed).toHaveBeenCalled();
  });

  it('backs out without touching anything', async () => {
    await show('one', 'two');
    button('Replace all media (2)')!.click();
    await fixture.whenStable();
    button('Cancel')!.click();
    await fixture.whenStable();
    http.expectNone('/api/confirm-all');
    expect(button('Replace all media (2)')).toBeTruthy();
  });

  it('forgets the first click once the bar has gone', async () => {
    await show('one', 'two');
    button('Replace all media (2)')!.click();
    await fixture.whenStable();
    await show('one');
    await show('one', 'two');
    expect(button('Replace all media (2)')).toBeTruthy();
  });
});

describe('finished skips', () => {
  let fixture: ComponentFixture<QueuePanelComponent>;
  let store: StoreService;

  const skipped = (changes: Partial<JobPublic>): JobPublic => ({
    id: 'one', name: 'IMG_8138.MOV', media: 'video', status: 'skipped',
    log: 'Source is already HEVC, which is on the skip list (Skip Codecs in Video settings)',
    skip_reason: 'HEVC', old_size: 3_500_000_000, new_size: null, ...changes,
  } as JobPublic);
  const finished = (): HTMLElement => fixture.nativeElement.querySelector('[aria-label="Finished"]');
  const show = async (job: JobPublic) => {
    store.jobs.set({ [job.id]: job });
    await fixture.whenStable();
  };

  beforeEach(() => {
    TestBed.configureTestingModule({
      imports: [QueuePanelComponent],
      providers: [provideHttpClient(), provideHttpClientTesting()],
    });
    fixture = TestBed.createComponent(QueuePanelComponent);
    store = TestBed.inject(StoreService);
  });

  it('names the reason and explains it on hover', async () => {
    await show(skipped({}));
    const badge = finished().querySelector<HTMLElement>('.badge')!;
    expect(badge.textContent!.trim()).toBe('skipped · HEVC');
    expect(badge.title).toContain('already HEVC');
  });

  it('shows a skip below the minimum as a skip, not as a saving', async () => {
    await show(skipped({ skip_reason: '<10% saved', log: 'Savings 6.0% < 10%', old_size: 100, new_size: 94 }));
    expect(finished().querySelector('.badge')!.textContent!.trim()).toBe('skipped · <10% saved');
    expect(finished().querySelector('li .text-success')).toBeNull();
  });
});

describe('Concurrent queue activity', () => {
  it('shows every running job and the global limit while confirmations wait', async () => {
    TestBed.configureTestingModule({
      imports: [QueuePanelComponent],
      providers: [provideHttpClient(), provideHttpClientTesting()],
    });
    const fixture = TestBed.createComponent(QueuePanelComponent);
    const store = TestBed.inject(StoreService);
    store.concurrentJobs.set(3);
    store.applyJobUpdate({ id: 'one', status: 'encoding', progress: 25, log: 'Encoding', new_size: null, savings: null, running: true });
    store.applyJobUpdate({ id: 'two', status: 'downloading', progress: 50, log: 'Downloading original', new_size: null, savings: null, running: true });
    store.applyJobUpdate({ id: 'confirmed', status: 'queued_replace', progress: 100, log: 'Confirmed, waiting for its turn', new_size: null, savings: null, running: false });
    await fixture.whenStable();
    const element: HTMLElement = fixture.nativeElement;
    const running = element.querySelector('[aria-label="Running"]')!;
    expect(running.textContent).toContain('Running 2 / 3');
    expect(running.querySelectorAll('li')).toHaveLength(2);
    expect(element.querySelector('[aria-label="Waiting"]')!.textContent).toContain('confirmed');
    expect(element.querySelector('[aria-label="Waiting"] button[aria-label="Cancel"]')).toBeNull();
    store.applyJobUpdate({ id: 'one', status: 'review', progress: 100, log: 'Ready', new_size: 50, savings: 50, running: false });
    await fixture.whenStable();
    expect(running.textContent).toContain('Running 1 / 3');
    expect(store.activeIds()).toEqual(['two']);
  });
});

describe('review bench pages', () => {
  let fixture: ComponentFixture<QueuePanelComponent>;
  let store: StoreService;

  const element = (): HTMLElement => fixture.nativeElement;
  const cards = () => element().querySelectorAll('[aria-label="Awaiting review"] article').length;
  const pager = () => element().querySelector('[aria-label="Review pages"]');
  const next = () => element().querySelector('[aria-label="Next reviews"]') as HTMLButtonElement;
  const show = async (count: number) => {
    store.jobs.set(Object.fromEntries(Array.from({ length: count }, (_, i) => [`r${i}`, reviewed(`r${i}`)])));
    await fixture.whenStable();
  };

  beforeEach(() => {
    TestBed.configureTestingModule({
      imports: [QueuePanelComponent],
      providers: [provideHttpClient(), provideHttpClientTesting()],
    });
    fixture = TestBed.createComponent(QueuePanelComponent);
    store = TestBed.inject(StoreService);
  });

  it('shows ten reviews a page while replace all covers every review', async () => {
    await show(23);
    expect(cards()).toBe(10);
    expect(pager()!.textContent).toContain('1 of 3');
    expect(next().disabled).toBe(false);
    for (const page of [2, 3]) {
      next().click();
      await fixture.whenStable();
      expect(pager()!.textContent).toContain(`${page} of 3`);
      expect(element().textContent).toContain('Replace all media (23)');
    }
    expect(cards()).toBe(3);
    expect(next().disabled).toBe(true);
    expect(fixture.componentInstance.reviewJobs.length).toBe(23);
  });

  it('enables replace all only once every review was shown', async () => {
    const http = TestBed.inject(HttpTestingController);
    const bulk = () => [...element().querySelectorAll('button')]
      .find(b => b.textContent!.trim().startsWith('Replace all media')) as HTMLButtonElement;
    await show(11);
    expect(bulk().disabled).toBe(true);
    expect(element().textContent).toContain('1 not shown yet');
    fixture.componentInstance.replaceAll();
    http.expectNone('/api/confirm-all');
    next().click();
    await fixture.whenStable();
    expect(bulk().disabled).toBe(false);
    // Another ten land: r11 to r19 on this page, r20 on one not opened yet.
    await show(21);
    expect(bulk().disabled).toBe(true);
    expect(element().textContent).toContain('1 not shown yet');
    next().click();
    await fixture.whenStable();
    bulk().click();
    fixture.componentInstance.replaceAll();
    expect(http.expectOne('/api/confirm-all').request.body.ids).toHaveLength(21);
  });

  it('takes back the first click when a new review arrives, even in view', async () => {
    await show(2);
    fixture.componentInstance.confirmingAll.set(true);
    await show(3);
    expect(fixture.componentInstance.confirmingAll()).toBe(false);
    expect(fixture.componentInstance.unseenReviews()).toBe(0);
  });

  it('forgets a review that left the bench and came back with a new result', async () => {
    await show(11);
    next().click();
    await fixture.whenStable();
    fixture.componentInstance.goToReviewPage(1);
    await fixture.whenStable();
    expect(fixture.componentInstance.unseenReviews()).toBe(0);
    await show(10);
    await show(11);
    expect(fixture.componentInstance.unseenReviews()).toBe(1);
  });

  it('moves back a page when the last review on it is resolved', async () => {
    await show(11);
    next().click();
    await fixture.whenStable();
    expect(cards()).toBe(1);
    const { r10, ...rest } = store.jobs();
    store.jobs.set({ ...rest, r10: { ...r10, status: 'done' } });
    await fixture.whenStable();
    expect(cards()).toBe(10);
    expect(pager()).toBeNull();
  });

  it('shows no pager for ten reviews or fewer', async () => {
    await show(10);
    expect(cards()).toBe(10);
    expect(pager()).toBeNull();
  });
});
