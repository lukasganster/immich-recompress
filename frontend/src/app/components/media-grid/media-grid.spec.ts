import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { ComponentFixture, TestBed } from '@angular/core/testing';
import { StoreService } from '../../services/store.service';
import { MediaGridComponent } from './media-grid';

describe('MediaGridComponent tag filter', () => {
  let fixture: ComponentFixture<MediaGridComponent>;
  let store: StoreService;
  let http: HttpTestingController;

  beforeEach(() => {
    vi.useFakeTimers();
    vi.stubGlobal('CSSStyleSheet', class { replaceSync(): void { /* not needed here */ } });
    vi.stubGlobal('ResizeObserver', class { observe(): void { /* */ } disconnect(): void { /* */ } });
    TestBed.configureTestingModule({ providers: [provideHttpClient(), provideHttpClientTesting()] });
    TestBed.overrideComponent(MediaGridComponent, { set: { template: '', imports: [] } });
    fixture = TestBed.createComponent(MediaGridComponent);
    store = TestBed.inject(StoreService);
    http = TestBed.inject(HttpTestingController);
  });

  afterEach(() => {
    fixture.destroy();
    http.verify();
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  /** Let effects and the debounce run, then return the tags of new requests. */
  const requests = (ms = 1000) => {
    TestBed.tick();
    vi.advanceTimersByTime(ms);
    return http.match(r => r.url === '/api/assets').map(request => {
      request.flush({ assets: [], total: 0 });
      return [request.request.params.get('exclude_tag'), request.request.params.get('page')];
    });
  };
  const rename = (name: string) => store.settings.update(s => ({ ...s, tag_name: name }));
  const filter = (excludeTagged: boolean) => store.metadata.update(m => ({ ...m, excludeTagged }));

  it('reloads from the first page when the tag name changes while the filter is active', () => {
    filter(true);
    fixture.componentInstance.load();
    expect(requests()).toEqual([['Recompressed', '1']]);
    store.page.set(3);
    rename('Sma');
    expect(requests(100)).toEqual([]);
    rename('Small');
    expect(requests()).toEqual([['Small', '1']]);
    expect(requests()).toEqual([]);
  });

  it('does not reload for a name that is typed and taken back', () => {
    filter(true);
    fixture.componentInstance.load();
    requests();
    rename('Small');
    requests(100);
    rename('Recompressed');
    expect(requests()).toEqual([]);
  });

  it('does not load by itself without a list or without the filter', () => {
    filter(true);
    rename('Small');
    expect(requests()).toEqual([]);
    filter(false);
    fixture.componentInstance.load();
    expect(requests()).toEqual([[null, '1']]);
    rename('Other');
    expect(requests()).toEqual([]);
  });

  it('requests once when Select media turns the filter on', () => {
    fixture.componentInstance.load();
    requests();
    filter(true);
    fixture.componentInstance.load(true);
    expect(requests()).toEqual([['Recompressed', '1']]);
  });
});
