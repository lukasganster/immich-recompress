import { inject, Injectable } from '@angular/core';
import { HttpClient } from '@angular/common/http';
import { Observable } from 'rxjs';
import {
  Capabilities, JobsResponse, ServerSettings, Settings, StatusResponse, VideoDetail,
  VideosResponse, VideoSummary, User, KeyOwner, MediaType, SortField, SortOrder,
  CaptureDateFilter, BrowseOption, MetadataFilter,
} from '../models/api.models';

@Injectable({ providedIn: 'root' })
export class ApiService {
  private readonly http = inject(HttpClient);

  status(): Observable<StatusResponse> {
    return this.http.get<StatusResponse>('/api/status');
  }

  capabilities(): Observable<Capabilities> {
    return this.http.get<Capabilities>('/api/capabilities');
  }

  assets(params: {
    page: number; per_page: number; sort: SortField; order: SortOrder;
    media: MediaType; min_mb: number; codec?: string; user?: string; search?: string;
    keys?: number[]; captureDates?: CaptureDateFilter; metadata?: MetadataFilter;
    max_mb?: number | null; min_mp?: number | null; max_mp?: number | null;
    formats?: string[]; jxl_lossless?: boolean; refresh?: boolean;
    excludeTag?: string;
  }): Observable<VideosResponse> {
    const p: Record<string, string> = {
      page: String(params.page), per_page: String(params.per_page),
      sort: params.sort, order: params.order, media: params.media,
      min_mb: String(params.min_mb),
    };
    if (params.codec) p['codec'] = params.codec;
    if (params.user) p['user'] = params.user;
    if (params.search) p['search'] = params.search;
    if (params.keys && params.keys.length) p['keys'] = params.keys.join(',');
    if (params.captureDates?.dateFrom) p['date_from'] = params.captureDates.dateFrom;
    if (params.captureDates?.dateTo) p['date_to'] = params.captureDates.dateTo;
    if (params.captureDates && (params.captureDates.dateFrom || params.captureDates.dateTo)) {
      p['timezone'] = params.captureDates.timezone;
    }
    for (const field of ['max_mb', 'min_mp', 'max_mp'] as const) {
      if (params[field] != null) p[field] = String(params[field]);
    }
    if (params.jxl_lossless) p['jxl_lossless'] = '1';
    if (params.refresh) p['refresh'] = '1';
    if (params.excludeTag) p['exclude_tag'] = params.excludeTag;
    if (params.metadata?.albumId) p['album_id'] = params.metadata.albumId;
    for (const field of ['city', 'state', 'country'] as const) {
      if (params.metadata?.[field]) p[field] = params.metadata[field];
    }
    return this.http.get<VideosResponse>('/api/assets', {
      params: {
        ...p,
        ...(params.metadata?.personIds.length ? { person_id: params.metadata.personIds } : {}),
        ...(params.formats?.length ? { format: params.formats } : {}),
        ...(params.metadata?.excludedPersonIds.length ? { exclude_person_id: params.metadata.excludedPersonIds } : {}),
      },
    });
  }

  browseOptions(kind: 'albums' | 'people', keys: number[]): Observable<{ items: BrowseOption[] }> {
    const params: Record<string, string> = keys.length ? { keys: keys.join(',') } : {};
    return this.http.get<{ items: BrowseOption[] }>(`/api/browse/${kind}`, { params });
  }

  keyOwners(): Observable<{ owners: KeyOwner[] }> {
    return this.http.get<{ owners: KeyOwner[] }>('/api/keys');
  }

  assetDetail(id: string): Observable<VideoDetail> {
    return this.http.get<VideoDetail>(`/api/asset/${encodeURIComponent(id)}`);
  }

  users(): Observable<{ users: User[] }> {
    return this.http.get<{ users: User[] }>('/api/users');
  }

  jobs(): Observable<JobsResponse> {
    return this.http.get<JobsResponse>('/api/jobs');
  }

  setConcurrentJobs(value: number): Observable<ServerSettings> {
    return this.http.put<ServerSettings>('/api/settings', { concurrent_jobs: value });
  }

  enqueue(ids: string[], names: Record<string, string>, sizes: Record<string, number>, settings: Settings, medias: Record<string, string> = {}, downloadOnly = false): Observable<{ added: string[] }> {
    return this.http.post<{ added: string[] }>('/api/enqueue', {
      ...settings, ids, names, sizes, medias, download_only: downloadOnly,
    });
  }

  resolve(items: string[]): Observable<{ assets: VideoSummary[]; errors: { input: string; reason: string }[] }> {
    return this.http.post<{ assets: VideoSummary[]; errors: { input: string; reason: string }[] }>(
      '/api/resolve', { items });
  }

  cancel(id: string): Observable<{ ok: boolean }> {
    return this.http.post<{ ok: boolean }>(`/api/cancel/${encodeURIComponent(id)}`, {});
  }

  confirm(id: string): Observable<{ ok: boolean }> {
    return this.http.post<{ ok: boolean }>(`/api/confirm/${encodeURIComponent(id)}`, {});
  }

  confirmAll(ids: string[]): Observable<{ confirmed: string[]; skipped: string[] }> {
    return this.http.post<{ confirmed: string[]; skipped: string[] }>('/api/confirm-all', { ids });
  }

  discard(id: string): Observable<{ ok: boolean }> {
    return this.http.post<{ ok: boolean }>(`/api/discard/${encodeURIComponent(id)}`, {});
  }

  clearDone(): Observable<{ removed: string[] }> {
    return this.http.post<{ removed: string[] }>('/api/clear', {});
  }

  thumbnailUrl(id: string, size = 'thumbnail'): string {
    return `/api/thumbnail/${encodeURIComponent(id)}?size=${size}`;
  }

  keyOwnerAvatarUrl(keyIdx: number, version?: string): string {
    return `/api/keys/${keyIdx}/avatar${version ? '?v=' + encodeURIComponent(version) : ''}`;
  }

  downloadUrl(id: string, name?: string): string {
    return `/api/download/${encodeURIComponent(id)}${name ? '?name=' + encodeURIComponent(name) : ''}`;
  }

  playbackUrl(id: string): string {
    return `/api/playback/${encodeURIComponent(id)}`;
  }

  previewUrl(id: string): string {
    return `/api/preview/${encodeURIComponent(id)}`;
  }

  /** The recompressed motion video of a Photos tab job. */
  motionPreviewUrl(id: string): string {
    return `${this.previewUrl(id)}?part=motion`;
  }
}
