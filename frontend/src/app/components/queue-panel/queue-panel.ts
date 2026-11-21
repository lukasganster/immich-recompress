import { ChangeDetectionStrategy, Component, computed, effect, inject, output, signal, untracked } from '@angular/core';
import { NgClass } from '@angular/common';
import {
  mdiArrowRight,
  mdiCheck,
  mdiChevronLeft,
  mdiChevronRight,
  mdiClose,
  mdiDeleteOutline,
  mdiEyeOutline,
  mdiFileReplaceOutline,
  mdiOpenInNew,
} from '@mdi/js';
import { IconComponent } from '../icon/icon';
import { StoreService } from '../../services/store.service';
import { ApiService } from '../../services/api.service';
import { JobPublic, JobStatus } from '../../models/api.models';
import { CANCELLABLE, statusLabel, WAITING } from '../../utils/job-status';
import { replacedSizes, savedBytes, savedPercent } from '../../utils/saved-size';

export const REVIEW_PAGE_SIZE = 10;

@Component({
  selector: 'app-queue-panel',
  standalone: true,
  imports: [NgClass, IconComponent],
  changeDetection: ChangeDetectionStrategy.OnPush,
  templateUrl: './queue-panel.html',
  styleUrl: './queue-panel.css',
})
export class QueuePanelComponent {
  readonly store = inject(StoreService);
  private readonly api = inject(ApiService);

  readonly mdiArrowRight = mdiArrowRight;
  readonly REVIEW_PAGE_SIZE = REVIEW_PAGE_SIZE;
  readonly mdiCheck = mdiCheck;
  readonly mdiChevronLeft = mdiChevronLeft;
  readonly mdiChevronRight = mdiChevronRight;
  readonly mdiClose = mdiClose;
  readonly mdiDeleteOutline = mdiDeleteOutline;
  readonly mdiEyeOutline = mdiEyeOutline;
  readonly mdiFileReplaceOutline = mdiFileReplaceOutline;
  readonly mdiOpenInNew = mdiOpenInNew;

  readonly reviewRequested = output<string>();
  readonly jobsRefresh = output<void>();

  /** The page the user asked for. Read currentReviewPage, which stays in range. */
  readonly reviewPage = signal(1);
  readonly reviewPageCount = computed(() =>
    Math.max(1, Math.ceil(this.reviewJobs.length / REVIEW_PAGE_SIZE)));
  readonly currentReviewPage = computed(() => Math.min(this.reviewPage(), this.reviewPageCount()));

  /** The bulk replace is waiting for its second click. */
  readonly confirmingAll = signal(false);

  /** Reviews whose card has been on screen since they reached the bench. */
  private readonly seenReviews = signal<ReadonlySet<string>>(new Set());
  /** Reviews on a page not opened yet. Replace all waits until there are none. */
  readonly unseenReviews = computed(() =>
    this.reviewJobs.filter(([id]) => !this.seenReviews().has(id)).length);

  constructor() {
    effect(() => {
      const shown = new Set(this.pagedReviewJobs.map(([id]) => id));
      const seen = untracked(this.seenReviews);
      const ids = this.reviewJobs.map(([id]) => id);
      // A new review was not part of the first click, even if its card is on screen.
      if (ids.some(id => !seen.has(id))) this.confirmingAll.set(false);
      // Ids that left the bench are dropped: the same asset can come back with a new result.
      this.seenReviews.set(new Set(ids.filter(id => seen.has(id) || shown.has(id))));
    });
    // The bar leaves with the second-to-last review, and must not come back
    // half-confirmed the next time two results land on the bench.
    effect(() => {
      if (this.reviewJobs.length < 2) this.confirmingAll.set(false);
    });
  }

  get orderedJobs(): [string, JobPublic][] {
    const jobs = this.store.jobs();
    const active = this.store.activeIds();
    return Object.entries(jobs).sort(([a], [b]) => {
      if (active.includes(a) && !active.includes(b)) return -1;
      if (active.includes(b) && !active.includes(a)) return 1;
      return 0;
    });
  }

  cancel(id: string): void {
    this.api.cancel(id).subscribe(() => this.jobsRefresh.emit());
  }

  confirmReplace(id: string): void {
    this.api.confirm(id).subscribe(() => this.jobsRefresh.emit());
  }

  replaceAll(): void {
    this.confirmingAll.set(false);
    if (this.unseenReviews()) return;
    const ids = this.reviewJobs.map(([id]) => id);
    this.api.confirmAll(ids).subscribe(() => this.jobsRefresh.emit());
  }

  discard(id: string): void {
    this.api.discard(id).subscribe(() => this.jobsRefresh.emit());
  }

  clearDone(): void {
    this.api.clearDone().subscribe(() => this.jobsRefresh.emit());
  }

  isActive(id: string): boolean {
    const st = this.store.jobs()[id]?.status;
    return this.store.activeIds().includes(id) || this.store.isBusy(st as JobStatus);
  }

  /** Replacing is asynchronous but irreversible, so only queue and encoder
   * states expose cancellation. This mirrors the backend contract. */
  isCancellable(j: JobPublic): boolean {
    return CANCELLABLE.has(j.status);
  }

  get immichUrl(): string { return this.store.immichUrl(); }

  /** Open the job's asset in Immich. Replaced jobs link to the new asset
   *  (the original is trashed); everything else links to the job's own id. */
  openInImmich(id: string, j: JobPublic): void {
    const base = this.store.immichUrl();
    if (!base) return;
    const target = j.new_id || id;
    window.open(`${base}/photos/${encodeURIComponent(target)}`, '_blank', 'noopener');
  }

  humanMB(bytes: number | null | undefined): string {
    if (!bytes) return '0 MB';
    const mb = bytes / (1024 * 1024);
    if (mb >= 1024) return (mb / 1024).toFixed(2) + ' GB';
    return mb.toFixed(1) + ' MB';
  }

  readonly statusLabel = statusLabel;

  formatLabel(j: JobPublic): string {
    const from = j.codec ? j.codec.toUpperCase() : '?';
    if (j.media === 'motionphoto') {
      return j.motion_action === 'recompress' ? 'Live Photo motion → recompressed' : 'Live Photo → still';
    }
    if (j.still_kept) return 'Live Photo motion → recompressed';
    if (j.media === 'image') {
      return j.new_codec === 'JPEG XL' || j.photo_format === 'jxl'
        ? `${from} → JPEG XL · .jxl`
        : `${from} → JPEG · .jpg`;
    }
    const target = j.new_codec?.toUpperCase() ?? this.store.encoderLabel(j.encoder);
    return `${from} → ${target} · .mp4`;
  }

  /* ── the bench ──────────────────────────────────────────────────────
     Product principle 1: nothing is replaced unseen. The comparison lives
     here permanently rather than behind a modal, so the four groups below
     are ordered by what needs the user's attention, not by job id. */

  /** Jobs waiting on a decision. These get the full side-by-side. */
  get reviewJobs(): [string, JobPublic][] {
    return this.entries().filter(([, j]) => j.status === 'review');
  }

  /** The reviews shown as cards. Replace all covers every review, once all were shown. */
  get pagedReviewJobs(): [string, JobPublic][] {
    const start = (this.currentReviewPage() - 1) * REVIEW_PAGE_SIZE;
    return this.reviewJobs.slice(start, start + REVIEW_PAGE_SIZE);
  }

  goToReviewPage(page: number): void {
    this.reviewPage.set(Math.min(Math.max(1, page), this.reviewPageCount()));
  }

  /** Jobs currently holding a server processing slot. */
  get runningJobs(): [string, JobPublic][] {
    return this.entries().filter(([id]) => this.isActive(id));
  }

  get waitingJobs(): [string, JobPublic][] {
    return this.entries().filter(([id, j]) => WAITING.has(j.status) && !this.isActive(id));
  }

  /** Everything already resolved, plus anything that failed. */
  get finishedJobs(): [string, JobPublic][] {
    return this.entries().filter(([id, j]) =>
      j.status !== 'review' && !WAITING.has(j.status) && !this.isActive(id));
  }

  private entries(): [string, JobPublic][] {
    return Object.entries(this.store.jobs());
  }

  /** What replacing everything on the bench would reclaim. */
  get reviewSavedBytes(): number {
    return this.reviewJobs.reduce((total, [, j]) => total + this.savedBytes(j), 0);
  }

  readonly replacedSizes = replacedSizes;
  readonly savedBytes = savedBytes;

  savedPct(j: JobPublic): number {
    return Math.round(savedPercent(j));
  }

  /** A Live Photo whose motion clip is stripped has no recompressed file to
   *  show, so the bench states the outcome instead of comparing two sizes. */
  isMotionStrip(j: JobPublic): boolean {
    return j.media === 'motionphoto' && j.motion_action !== 'recompress';
  }

  /** The original, straight from Immich. */
  thumbUrl(id: string): string {
    return this.api.thumbnailUrl(id, 'preview');
  }

  /** The small Immich thumbnail used by the job rows. */
  rowThumbUrl(id: string): string {
    return this.api.thumbnailUrl(id);
  }

  /** The encoded output itself, so the "after" pane shows the actual file
   *  that would replace the original rather than a copy of the original's
   *  thumbnail. Video renders as a <video> so its first frame is the still. */
  outputUrl(id: string): string {
    return this.api.previewUrl(id);
  }

  motionUrl(id: string): string {
    return this.api.motionPreviewUrl(id);
  }
}
