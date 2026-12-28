import { ChangeDetectionStrategy, Component, HostListener, inject, output, signal } from '@angular/core';
import { CdkTrapFocus } from '@angular/cdk/a11y';
import { mdiClose, mdiFileReplaceOutline } from '@mdi/js';
import { IconComponent } from '../icon/icon';
import { ApiService } from '../../services/api.service';
import { StoreService } from '../../services/store.service';
import { JobPublic } from '../../models/api.models';
import { qualityTerm } from '../../utils/quality-scale';
import { savedBytes, savedPercent } from '../../utils/saved-size';

@Component({
  selector: 'app-review-modal',
  standalone: true,
  imports: [CdkTrapFocus, IconComponent],
  changeDetection: ChangeDetectionStrategy.OnPush,
  templateUrl: './review-modal.html',
  styleUrl: './review-modal.css',
})
export class ReviewModalComponent {
  readonly mdiClose = mdiClose;
  readonly mdiFileReplaceOutline = mdiFileReplaceOutline;

  private readonly api = inject(ApiService);
  readonly store = inject(StoreService);

  readonly closed = output<void>();
  readonly open = signal(false);
  readonly currentId = signal<string | null>(null);
  readonly currentJob = signal<JobPublic | null>(null);

  show(id: string): void {
    const job = this.store.jobs()[id];
    if (!job) return;
    this.currentId.set(id);
    this.currentJob.set(job);
    this.open.set(true);
  }

  hide(): void {
    this.open.set(false);
    this.currentId.set(null);
    this.currentJob.set(null);
    this.closed.emit();
  }

  confirm(): void {
    const id = this.currentId();
    if (id) this.api.confirm(id).subscribe(() => this.hide());
  }

  discard(): void {
    const id = this.currentId();
    if (id) this.api.discard(id).subscribe(() => this.hide());
  }

  humanMB(bytes: number | null | undefined): string {
    if (!bytes) return '0 MB';
    const mb = bytes / (1024 * 1024);
    if (mb >= 1024) return (mb / 1024).toFixed(2) + ' GB';
    return mb.toFixed(1) + ' MB';
  }

  readonly savedBytes = savedBytes;

  pct(j: JobPublic): string {
    return savedPercent(j).toFixed(1);
  }

  /** A motion-photo job whose motion video is being recompressed (vs. removed). */
  isMotionRecompress(j: JobPublic): boolean {
    return j.media === 'motionphoto' && j.motion_action === 'recompress';
  }

  formatLabel(j: JobPublic): string {
    const from = j.codec ? j.codec.toUpperCase() : '?';
    if (j.media === 'motionphoto') {
      return j.motion_action === 'recompress'
        ? 'Live Photo motion → recompressed (HEVC)'
        : 'Live Photo → still (motion video removed)';
    }
    if (j.still_kept) return 'Live Photo motion → recompressed (HEVC)';
    if (j.media === 'image') {
      return j.new_codec === 'JPEG XL' || j.photo_format === 'jxl'
        ? `${from} → JPEG XL · .jxl`
        : `${from} → JPEG · .jpg`;
    }
    return `${from} → ${this.store.encoderLabel(j.encoder)} · .mp4`;
  }

  /** Only a JPEG repacked without decoding keeps exact JPEG reconstruction.
   *  Jobs from before `pixel_path` was recorded fall back to the source format. */
  losslessLabel(j: JobPublic): string {
    const repacked = j.pixel_path === false
      || (j.pixel_path == null && ['JPG', 'JPEG', 'JPE', 'JFIF'].includes(j.codec ?? ''));
    return repacked ? 'Lossless JPEG reconstruction' : 'Lossless JPEG XL';
  }

  /** Encoder summary line: friendly label, quality on its own scale, and preset for
   *  software encoders only (hardware encoders don't use HandBrake presets). */
  encoderDetail(j: JobPublic): string {
    const e = this.store.encoders().find(x => x.id === j.encoder);
    const term = qualityTerm(e);
    const head = `${this.store.encoderLabel(j.encoder)} · ${term} ${j.quality}`;
    return (!e || !e.hw) ? `${head} · ${j.preset}` : head;
  }

  previewUrl(id: string): string {
    return this.api.previewUrl(id);
  }

  motionUrl(id: string): string {
    return this.api.motionPreviewUrl(id);
  }

  /** The untouched original video, streamed from Immich for comparison. */
  originalUrl(id: string): string {
    return this.api.playbackUrl(id);
  }

  thumbUrl(id: string): string {
    return this.api.thumbnailUrl(id, 'preview');
  }

  @HostListener('document:keydown.escape')
  onEscape(): void {
    if (this.open()) this.hide();
  }
}
