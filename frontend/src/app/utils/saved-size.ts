import { JobPublic } from '../models/api.models';

/** Total size before and after, over only the parts that will be replaced: a
 *  Photos tab job can replace the still, its motion video or both. */
export function replacedSizes(j: JobPublic): { before: number; after: number } {
  const video = j.video_new_size != null;
  return {
    before: (j.still_kept ? 0 : j.old_size ?? 0) + (video ? j.video_old_size ?? 0 : 0),
    after: (j.still_kept ? 0 : j.new_size ?? 0) + (video ? j.video_new_size! : 0),
  };
}

export function savedBytes(j: JobPublic): number {
  const { before, after } = replacedSizes(j);
  return Math.max(0, before - after);
}

/** Percent of the replaced parts reclaimed, unrounded. */
export function savedPercent(j: JobPublic): number {
  const { before } = replacedSizes(j);
  return before ? savedBytes(j) / before * 100 : 0;
}
