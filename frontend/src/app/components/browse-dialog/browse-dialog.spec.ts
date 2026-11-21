import { TestBed } from '@angular/core/testing';
import { of, Subject, throwError } from 'rxjs';
import { vi } from 'vitest';
import { BrowseDialogComponent } from './browse-dialog';
import { ApiService } from '../../services/api.service';
import { StoreService } from '../../services/store.service';
import { BrowseOption, emptyMetadataFilter } from '../../models/api.models';

const album: BrowseOption = { id: 'album-a', name: 'Holiday', owner_id: 'user-a', key_indices: [0] };
const alex: BrowseOption = { id: 'person-a', name: 'Alex', owner_id: '', key_indices: [0] };
const robin: BrowseOption = { id: 'person-b', name: 'Robin', owner_id: '', key_indices: [0] };

describe('BrowseDialogComponent', () => {
  let store: StoreService;
  let component: BrowseDialogComponent;
  let fixture: ReturnType<typeof TestBed.createComponent<BrowseDialogComponent>>;
  let options: ReturnType<typeof vi.fn>;

  beforeEach(() => {
    const saved = new Map<string, string>();
    vi.stubGlobal('localStorage', {
      getItem: (key: string) => saved.get(key) ?? null,
      setItem: (key: string, value: string) => saved.set(key, value),
      removeItem: (key: string) => saved.delete(key),
    });
    options = vi.fn((kind: string) => of({ items: kind === 'albums' ? [album] : [alex] }));
    TestBed.configureTestingModule({ providers: [{ provide: ApiService, useValue: { browseOptions: options, keyOwnerAvatarUrl: (idx: number, v?: string) => `/api/keys/${idx}/avatar?v=${v}` } }] });
    store = TestBed.inject(StoreService);
    store.immichVersion.set('3.3.0');
    store.keyOwners.set([
      { key_idx: 0, id: 'user-a', name: 'Library A', email: '' },
      { key_idx: 1, id: 'user-b', name: 'Library B', email: '' },
    ]);
    fixture = TestBed.createComponent(BrowseDialogComponent);
    component = fixture.componentInstance;
  });

  afterEach(() => vi.unstubAllGlobals());

  function show(): void { component.show(); fixture.detectChanges(); }

  it('shows owner profile pictures and falls back to the icon when one fails', () => {
    store.keyOwners.set([
      { key_idx: 0, id: 'user-a', name: 'Library A', email: '', has_avatar: true, avatar_version: 't1' },
      { key_idx: 1, id: 'user-b', name: 'Library B', email: '', has_avatar: false },
    ]);
    show();
    const rows = () => Array.from(fixture.nativeElement.querySelectorAll('.select-row')) as HTMLElement[];
    expect(rows().length).toBe(2);
    const img = rows()[0].querySelector('img.owner-avatar') as HTMLImageElement;
    expect(img.getAttribute('src')).toBe('/api/keys/0/avatar?v=t1');
    expect(rows()[1].querySelector('img')).toBeNull();
    img.dispatchEvent(new Event('error'));
    fixture.detectChanges();
    expect(rows()[0].querySelector('img')).toBeNull();
    expect(rows()[0].querySelector('app-icon')).not.toBeNull();
  });

  it('keeps drafts separate until Apply and persists filter values', () => {
    show();
    component.setMetadata('albumId', album.id);
    component.togglePerson(alex.id);
    component.setMetadata('city', ' Vienna ');
    expect(store.metadata()).toEqual(emptyMetadataFilter());
    component.onApply();
    expect(store.metadata()).toEqual({ ...emptyMetadataFilter(), albumId: album.id, personIds: [alex.id], city: 'Vienna' });
    expect(component.open()).toBe(false);
    expect(JSON.parse(localStorage.getItem('immich_browse')!).metadata).toEqual(store.metadata());
    store.metadata.set(emptyMetadataFilter());
    store.loadFromStorage();
    expect(store.metadata().personIds).toEqual([alex.id]);
  });

  it('includes one person and excludes another through the chips', () => {
    options.mockImplementation((kind: string) => of({ items: kind === 'albums' ? [album] : [alex, robin] }));
    show();
    const el = fixture.nativeElement as HTMLElement;
    const people = () => el.querySelector('[aria-label^="People to"]') as HTMLElement;
    const chip = (name: string) => Array.from(people().querySelectorAll('.person-chip'))
      .find(c => c.textContent!.includes(name)) as HTMLElement;
    const box = (name: string) => chip(name).querySelector('input') as HTMLInputElement;
    const click = (target: HTMLElement) => { target.click(); fixture.detectChanges(); };
    const mode = (label: string) => Array.from(el.querySelectorAll('[aria-label="Include or exclude people"] button'))
      .find(b => b.textContent === label) as HTMLButtonElement;

    expect(people().getAttribute('aria-label')).toBe('People to include');
    click(box('Alex'));
    click(mode('Exclude'));
    expect(mode('Exclude').getAttribute('aria-pressed')).toBe('true');
    expect(people().getAttribute('aria-label')).toBe('People to exclude');
    click(box('Robin'));
    expect([box('Alex').checked, box('Robin').checked]).toEqual([false, true]);
    // The other list stays visible, for sighted users and in the label.
    expect(chip('Alex').classList).toContain('included');
    expect(chip('Alex').textContent).toContain('included');
    expect(chip('Robin').classList).toContain('excluded');
    expect(chip('Robin').textContent).toContain('excluded');
    expect(component.peopleSummary()).toBe('1 selected, 1 excluded');
    component.onApply();
    expect(store.metadata()).toEqual({ ...emptyMetadataFilter(), personIds: [alex.id], excludedPersonIds: [robin.id] });
    store.metadata.set(emptyMetadataFilter());
    store.loadFromStorage();
    expect(store.metadata().excludedPersonIds).toEqual([robin.id]);
  });

  it('never keeps a person in both lists', () => {
    show();
    component.togglePerson(alex.id);
    component.peopleMode.set('exclude');
    component.togglePerson(alex.id);
    expect(component.localMetadata()).toEqual({ ...emptyMetadataFilter(), excludedPersonIds: [alex.id] });
    component.peopleMode.set('include');
    component.togglePerson(alex.id);
    expect(component.localMetadata()).toEqual({ ...emptyMetadataFilter(), personIds: [alex.id] });
    component.togglePerson(alex.id);
    expect(component.localMetadata()).toEqual(emptyMetadataFilter());
  });

  it('opens in the mode of the saved people', () => {
    for (const [personIds, excludedPersonIds, mode] of [
      [[], [], 'include'], [[alex.id], [], 'include'], [[alex.id], [robin.id], 'include'], [[], [alex.id], 'exclude'],
    ] as const) {
      store.metadata.set({ ...emptyMetadataFilter(), personIds: [...personIds], excludedPersonIds: [...excludedPersonIds] });
      show();
      expect(component.peopleMode()).toBe(mode);
    }
    (fixture.nativeElement.querySelector('.person-chip input') as HTMLInputElement).click();
    expect(component.localMetadata()).toEqual(emptyMetadataFilter());
  });

  it('blocks a stale excluded person until people are cleared', () => {
    store.metadata.set({ ...emptyMetadataFilter(), excludedPersonIds: ['missing'] });
    show();
    expect(component.hasMetadata()).toBe(true);
    expect(component.unavailable()).toBe(true);
    component.onApply();
    expect(component.open()).toBe(true);
    component.clearPeople();
    component.onApply();
    expect(component.open()).toBe(false);
    expect(store.metadata()).toEqual(emptyMetadataFilter());
  });

  it('Cancel discards edits and search never silently drops a selected album', async () => {
    store.metadata.set({ ...emptyMetadataFilter(), albumId: album.id });
    show();
    component.albumSearch.set('no match');
    fixture.detectChanges();
    expect(component.filteredAlbums()).toEqual([]);
    expect(component.localMetadata().albumId).toBe(album.id);
    await fixture.whenStable();
    const selected = fixture.nativeElement.querySelector('select') as HTMLSelectElement;
    expect(selected.value).toBe(album.id);
    component.setMetadata('country', 'Austria');
    component.hide();
    show();
    expect(component.localMetadata().country).toBe('');
  });

  it('requires unavailable saved filters to be cleared explicitly', () => {
    store.metadata.set({ ...emptyMetadataFilter(), personIds: ['missing'] });
    show();
    expect(component.unavailable()).toBe(true);
    component.onApply();
    expect(component.open()).toBe(true);
    expect(component.localMetadata().personIds).toEqual(['missing']);
    component.setMetadata('personIds', []);
    component.onApply();
    expect(component.open()).toBe(false);
  });

  it('cancels stale discovery when libraries change', () => {
    const oldAlbums = new Subject<{ items: BrowseOption[] }>();
    const oldPeople = new Subject<{ items: BrowseOption[] }>();
    options.mockImplementationOnce(() => oldAlbums).mockImplementationOnce(() => oldPeople);
    show();
    expect(component.discoveryBusy()).toBe(true);
    component.toggleKey(0);
    fixture.detectChanges();
    oldAlbums.next({ items: [{ ...album, id: 'stale' }] });
    oldAlbums.complete();
    oldPeople.next({ items: [] });
    oldPeople.complete();
    expect(component.albums()[0].id).toBe(album.id);
    expect(options).toHaveBeenCalledWith('albums', [1]);
  });

  it('does not broaden no libraries into all libraries', () => {
    show();
    component.toggleKey(0);
    component.toggleKey(1);
    fixture.detectChanges();
    component.onApply();
    expect(component.open()).toBe(true);
    expect(component.localKeys().size).toBe(0);
  });

  it('does not broaden a removed saved library into all libraries', () => {
    store.keyOwners.set([{ key_idx: 0, id: 'user-a', name: 'Library A', email: '' }]);
    store.selectedKeys.set([99]);
    show();
    component.onApply();
    expect(component.localKeys().size).toBe(0);
    expect(component.open()).toBe(true);
    expect(store.selectedKeys()).toEqual([99]);
    expect(fixture.nativeElement.textContent).toContain('Library A');
    component.toggleKey(0);
    fixture.detectChanges();
    component.onApply();
    expect(component.open()).toBe(false);
  });

  it('initializes libraries that arrive after the dialog opens', () => {
    store.keyOwners.set([]);
    show();
    expect(component.localKeys().size).toBe(0);
    store.keyOwners.set([{ key_idx: 0, id: 'user-a', name: 'Library A', email: '' }]);
    fixture.detectChanges();
    expect([...component.localKeys()]).toEqual([0]);
    expect(options).toHaveBeenCalledWith('albums', [0]);
  });

  it('shows discovery errors and preserves requested filters', () => {
    store.metadata.set({ ...emptyMetadataFilter(), albumId: album.id });
    options.mockReturnValue(throwError(() => ({ error: { error: 'Missing album permission' } })));
    show();
    expect(fixture.nativeElement.textContent).toContain('Missing album permission');
    component.onApply();
    expect(component.open()).toBe(true);
    expect(component.localMetadata().albumId).toBe(album.id);
  });

  it('allows location-only filtering when album and people discovery is unavailable', () => {
    options.mockReturnValue(throwError(() => ({ error: { error: 'Missing people permission' } })));
    show();
    component.setMetadata('country', 'Austria');
    component.onApply();
    expect(component.open()).toBe(false);
    expect(store.metadata().country).toBe('Austria');
  });

  it('allows album-only filtering when people discovery fails', () => {
    options.mockImplementation(kind => kind === 'albums' ? of({ items: [album] })
      : throwError(() => ({ error: { error: 'Missing people permission' } })));
    show();
    expect(component.albums()).toEqual([album]);
    expect(component.peopleError()).toContain('Missing people permission');
    expect((fixture.nativeElement.querySelector('select') as HTMLSelectElement).disabled).toBe(false);
    component.setMetadata('albumId', album.id);
    component.onApply();
    expect(component.open()).toBe(false);
    expect(store.metadata().albumId).toBe(album.id);
  });

  it('allows people-only filtering when album discovery fails', () => {
    options.mockImplementation(kind => kind === 'people' ? of({ items: [alex] })
      : throwError(() => ({ error: { error: 'Missing album permission' } })));
    show();
    expect(component.people()).toEqual([alex]);
    expect(component.albumError()).toContain('Missing album permission');
    component.togglePerson(alex.id);
    component.onApply();
    expect(component.open()).toBe(false);
    expect(store.metadata().personIds).toEqual([alex.id]);
  });

  it('keeps a requested people filter blocked while its discovery is pending', () => {
    const pending = new Subject<{ items: BrowseOption[] }>();
    options.mockImplementation(kind => kind === 'albums' ? of({ items: [album] }) : pending);
    store.metadata.set({ ...emptyMetadataFilter(), albumId: album.id, personIds: [alex.id] });
    show();
    expect(component.unavailable()).toBe(false);
    component.onApply();
    expect(component.open()).toBe(true);
    pending.next({ items: [alex] });
    pending.complete();
    component.onApply();
    expect(component.open()).toBe(false);
  });

  it('restores old saved browse settings with no metadata constraints', () => {
    localStorage.setItem('immich_browse', JSON.stringify({ media: 'image', captureDateFrom: '2026-01-01' }));
    store.loadFromStorage();
    expect(store.media()).toBe('image');
    expect(store.captureDateFrom()).toBe('2026-01-01');
    expect(store.metadata()).toEqual(emptyMetadataFilter());
  });

  it('applies, persists and clears the filter for tagged assets', () => {
    store.settings.update(s => ({ ...s, tag_name: 'Small' }));
    show();
    const checkbox = () => fixture.nativeElement.querySelector('#browse-exclude-tagged') as HTMLInputElement;
    expect(checkbox().checked).toBe(false);
    expect(checkbox().closest('label')!.textContent).toContain('Leave out assets tagged "Small"');
    checkbox().click();
    expect(store.metadata().excludeTagged).toBe(false);
    component.onApply();
    expect(store.excludedTag()).toBe('Small');
    store.metadata.set(emptyMetadataFilter());
    store.loadFromStorage();
    expect(store.metadata().excludeTagged).toBe(true);

    show();
    expect(checkbox().checked).toBe(true);
    component.clearMetadata();
    fixture.detectChanges();
    expect(checkbox().checked).toBe(false);
  });

  it('cannot apply the tag filter before Immich 3.2', () => {
    store.immichVersion.set('3.1.0');
    store.metadata.set({ ...emptyMetadataFilter(), excludeTagged: true });
    show();
    expect(fixture.nativeElement.querySelector('#browse-exclude-tagged')).toBeNull();
    expect(fixture.nativeElement.textContent).toContain('tag filters require Immich 3.2');
    component.onApply();
    expect(component.open()).toBe(true);
    component.clearMetadata();
    component.onApply();
    expect(component.open()).toBe(false);
  });

  it('limits rendered people while preserving selection outside a search', () => {
    show();
    component.people.set(Array.from({ length: 75 }, (_, i) => ({ ...alex, id: `person-${i}`, name: `Person ${i}` })));
    component.togglePerson('person-74');
    expect(component.filteredPeople()).toHaveLength(50);
    component.peopleSearch.set('Person 74');
    expect(component.filteredPeople().map(p => p.id)).toEqual(['person-74']);
    expect(component.localMetadata().personIds).toEqual(['person-74']);
  });

  it('loads discovery when the server version arrives after opening', () => {
    store.immichVersion.set('');
    show();
    expect(options).not.toHaveBeenCalled();
    store.immichVersion.set('3.2.2');
    fixture.detectChanges();
    expect(options).toHaveBeenCalledTimes(2);
  });

  it('applies photo size and megapixel ranges and the lossless flag', () => {
    show();
    component.localTab.set('image');
    component.localPhotoMb.set(2);
    component.localPhotoMaxMb.set(10);
    component.localMinMp.set(5);
    component.localJxlLossless.set(true);
    fixture.detectChanges();
    expect(fixture.nativeElement.querySelector('#browse-photo-max')).not.toBeNull();
    expect(fixture.nativeElement.querySelector('#browse-min-mp')).not.toBeNull();
    component.onApply();
    expect(store.photoMaxMb()).toBe(10);
    expect(store.photoMinMp()).toBe(5);
    expect(store.photoMaxMp()).toBeNull();
    expect(store.jxlLosslessOnly()).toBe(true);
    const saved = JSON.parse(localStorage.getItem('immich_browse')!);
    expect([saved.photoMaxMb, saved.photoMinMp, saved.jxlLosslessOnly]).toEqual([10, 5, true]);
  });

  it('blocks a maximum below the minimum', () => {
    show();
    component.localTab.set('image');
    const apply = () => [...fixture.nativeElement.querySelectorAll('.modal-actions button')]
      .find((b: HTMLButtonElement) => b.textContent!.trim() === 'Apply') as HTMLButtonElement;
    for (const [min, max] of [['localPhotoMb', 'localPhotoMaxMb'], ['localMinMp', 'localMaxMp']] as const) {
      component[min].set(8);
      component[max].set(4);
      fixture.detectChanges();
      expect(fixture.nativeElement.querySelector('[role="alert"]')!.textContent).toContain('lower than the minimum');
      expect(apply().disabled).toBe(true);
      component.onApply();
      expect(component.open()).toBe(true);
      component[max].set(null);
      fixture.detectChanges();
      expect(apply().disabled).toBe(false);
    }
  });

  it('clears the format choice when a new scan is applied', () => {
    store.formatFilter.set(['TIFF']);
    show();
    component.onApply();
    expect(store.formatFilter()).toEqual([]);
  });

  it('keeps photo-only controls off the Live Photo tab', () => {
    show();
    component.localTab.set('motionphoto');
    fixture.detectChanges();
    expect(fixture.nativeElement.querySelector('#browse-photo-max')).not.toBeNull();
    expect(fixture.nativeElement.querySelector('#browse-min-mp')).toBeNull();
    expect(fixture.nativeElement.textContent).not.toContain('JPEG XL: lossless only');
  });

  describe('range sliders', () => {
    const label = (text: string) => [...fixture.nativeElement.querySelectorAll('.section-label')]
      .map((l: HTMLElement) => l.textContent!.replace(/\s+/g, ' ').trim()).find((t: string) => t.startsWith(text));
    const slider = (name: string) => fixture.nativeElement.querySelector(`app-range-slider[data-range="${name}"]`);

    it('reads an open maximum as at least the minimum', () => {
      show();
      component.localTab.set('image');
      component.localPhotoMb.set(2);
      component.localPhotoMaxMb.set(58);
      fixture.detectChanges();
      expect(label('Photo size')).toBe('Photo size: 2–58 MB');
      const high = slider('size').querySelectorAll('input[type="range"]')[1] as HTMLInputElement;
      high.value = '100';
      high.dispatchEvent(new Event('input'));
      fixture.detectChanges();
      expect(component.localPhotoMaxMb()).toBeNull();
      expect(label('Photo size')).toBe('Photo size: ≥ 2 MB');
    });

    it('keeps a typed maximum above the track', () => {
      show();
      component.localTab.set('image');
      fixture.detectChanges();
      const to = fixture.nativeElement.querySelector('#browse-photo-max') as HTMLInputElement;
      to.value = '200';
      to.dispatchEvent(new Event('input'));
      fixture.detectChanges();
      expect(component.localPhotoMaxMb()).toBe(200);
      expect(label('Photo size')).toContain('–200 MB');
      component.onApply();
      expect(store.photoMaxMb()).toBe(200);
    });

    it('describes the resolution range', () => {
      show();
      component.localTab.set('image');
      fixture.detectChanges();
      expect(label('Resolution')).toBe('Resolution: any');
      component.localMaxMp.set(12);
      fixture.detectChanges();
      expect(label('Resolution')).toBe('Resolution: any–12 MP');
      component.localMaxMp.set(null);
      component.localMinMp.set(5);
      fixture.detectChanges();
      expect(label('Resolution')).toBe('Resolution: ≥ 5 MP');
    });

    it('shows only the size slider on the Live Photo tab', () => {
      show();
      component.localTab.set('motionphoto');
      fixture.detectChanges();
      expect(slider('size')).not.toBeNull();
      expect(slider('resolution')).toBeNull();
      expect(label('Motion video size')).toBeTruthy();
    });
  });
});
