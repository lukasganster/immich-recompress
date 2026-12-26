import { TestBed } from '@angular/core/testing';
import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { ApiService } from './api.service';

describe('ApiService browse requests', () => {
  it('serializes all composed filters and repeated person IDs, included and excluded', () => {
    TestBed.configureTestingModule({ providers: [provideHttpClient(), provideHttpClientTesting()] });
    const api = TestBed.inject(ApiService);
    const http = TestBed.inject(HttpTestingController);
    api.assets({
      page: 2, per_page: 25, sort: 'size', order: 'desc', media: 'image', min_mb: 10,
      keys: [0, 1], user: 'user-a', search: 'holiday',
      captureDates: { dateFrom: '2026-01-01', dateTo: '2026-02-01', timezone: 'Europe/Vienna' },
      metadata: { albumId: 'album-a', personIds: ['person-a', 'person-b'], excludedPersonIds: ['person-c', 'person-d'], city: 'Vienna', state: 'Vienna', country: 'Austria', excludeTagged: true },
      excludeTag: 'Media/Recompressed',
    }).subscribe();
    const request = http.expectOne(r => r.url === '/api/assets');
    expect(request.request.params.getAll('person_id')).toEqual(['person-a', 'person-b']);
    expect(request.request.params.getAll('exclude_person_id')).toEqual(['person-c', 'person-d']);
    for (const [key, value] of Object.entries({ album_id: 'album-a', keys: '0,1', city: 'Vienna', state: 'Vienna', country: 'Austria',
      user: 'user-a', search: 'holiday', date_from: '2026-01-01', date_to: '2026-02-01', timezone: 'Europe/Vienna', page: '2',
      exclude_tag: 'Media/Recompressed' })) {
      expect(request.request.params.get(key)).toBe(value);
    }
    request.flush({ assets: [], total: 0 });
    http.verify();
  });
});
