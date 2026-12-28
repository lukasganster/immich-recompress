import { ChangeDetectionStrategy, Component, HostListener, OnDestroy, computed, effect, untracked, inject, output, signal } from '@angular/core';
import { CdkTrapFocus } from '@angular/cdk/a11y';
import { FormsModule } from '@angular/forms';
import { StoreService } from '../../services/store.service';
import { ApiService } from '../../services/api.service';
import { Subscription } from 'rxjs';
import {
  mdiAccountCircleOutline,
  mdiAccountMultipleOutline,
  mdiCheck,
  mdiClose,
  mdiHistory,
  mdiImageAlbum,
  mdiImageOutline,
  mdiLinkVariant,
  mdiMapMarkerOutline,
  mdiMinus,
  mdiMotionPlayOutline,
  mdiPlus,
  mdiTagOffOutline,
  mdiVideoOutline,
} from '@mdi/js';
import { IconComponent } from '../icon/icon';
import { RangeSliderComponent } from '../range-slider/range-slider';
import { BrowseOption, KeyOwner, MediaType, MetadataFilter, emptyMetadataFilter } from '../../models/api.models';

@Component({
  selector: 'app-browse-dialog',
  standalone: true,
  imports: [FormsModule, CdkTrapFocus, IconComponent, RangeSliderComponent],
  changeDetection: ChangeDetectionStrategy.OnPush,
  templateUrl: './browse-dialog.html',
  styleUrl: './browse-dialog.css',
})
export class BrowseDialogComponent implements OnDestroy {
  readonly store = inject(StoreService);
  private readonly api = inject(ApiService);
  readonly apply = output<void>();
  readonly cancel = output<void>();

  readonly mdiAccountCircleOutline = mdiAccountCircleOutline;
  readonly mdiAccountMultipleOutline = mdiAccountMultipleOutline;
  readonly mdiCheck = mdiCheck;
  readonly mdiClose = mdiClose;
  readonly mdiHistory = mdiHistory;
  readonly mdiImageAlbum = mdiImageAlbum;
  readonly mdiImageOutline = mdiImageOutline;
  readonly mdiLinkVariant = mdiLinkVariant;
  readonly mdiMapMarkerOutline = mdiMapMarkerOutline;
  readonly mdiMinus = mdiMinus;
  readonly mdiMotionPlayOutline = mdiMotionPlayOutline;
  readonly mdiPlus = mdiPlus;
  readonly mdiTagOffOutline = mdiTagOffOutline;
  readonly mdiVideoOutline = mdiVideoOutline;

  open = signal(false);
  // 'link' is a UI-only tab (add by link/ID), not a media type.
  localTab = signal<MediaType | 'link'>('video');
  localVideoGb = signal(0.5);
  localPhotoMb = signal(10);
  localPhotoMaxMb = signal<number | null>(null);
  localMinMp = signal<number | null>(null);
  localMaxMp = signal<number | null>(null);
  localJxlLossless = signal(false);
  readonly sizeLabel = computed(() => {
    const max = this.localPhotoMaxMb();
    return max === null ? `≥ ${this.localPhotoMb()} MB` : `${this.localPhotoMb()}–${max} MB`;
  });
  readonly resolutionLabel = computed(() => {
    const min = this.localMinMp(), max = this.localMaxMp();
    if (max !== null) return `${min ?? 'any'}–${max} MP`;
    return min ? `≥ ${min} MP` : 'any';
  });
  /** Megapixels and the lossless flag belong to the photo tab only. */
  readonly rangeError = computed(() => {
    const tab = this.localTab();
    if (tab !== 'image' && tab !== 'motionphoto') return '';
    const max = this.localPhotoMaxMb();
    if (max !== null && max < this.localPhotoMb()) return 'The maximum size must not be lower than the minimum.';
    const minMp = this.localMinMp(), maxMp = this.localMaxMp();
    if (tab === 'image' && minMp !== null && maxMp !== null && maxMp < minMp) {
      return 'The maximum megapixels must not be lower than the minimum.';
    }
    return '';
  });
  localDateFrom = signal('');
  localDateTo = signal('');
  localTimezone = signal('UTC');
  dateError = signal('');
  localMetadata = signal<MetadataFilter>(emptyMetadataFilter());
  albumSearch = signal('');
  peopleSearch = signal('');
  /** Which list a click on a person changes. Both lists stay visible on the chips. */
  peopleMode = signal<'include' | 'exclude'>('include');
  albums = signal<BrowseOption[]>([]);
  people = signal<BrowseOption[]>([]);
  albumsBusy = signal(false);
  peopleBusy = signal(false);
  albumError = signal('');
  peopleError = signal('');
  readonly discoveryBusy = computed(() => this.albumsBusy() || this.peopleBusy());
  readonly discoveryError = computed(() => [this.albumError(), this.peopleError()].filter(Boolean).join(' '));
  private discoveryRequest?: Subscription;
  private awaitingLibraries = false;
  readonly filteredAlbums = computed(() => this.albums().filter(a =>
    a.name.toLocaleLowerCase().includes(this.albumSearch().trim().toLocaleLowerCase())));
  readonly matchingPeople = computed(() => this.people().filter(p =>
    p.name.toLocaleLowerCase().includes(this.peopleSearch().trim().toLocaleLowerCase())));
  readonly filteredPeople = computed(() => this.matchingPeople().slice(0, 50));
  /** People the filter depends on, included or excluded. */
  private readonly chosenPeople = computed(() =>
    [...this.localMetadata().personIds, ...this.localMetadata().excludedPersonIds]);
  private readonly personMissing = computed(() =>
    this.chosenPeople().some(id => !this.people().some(p => p.id === id)));
  readonly selectedAlbumAvailable = computed(() => this.albums().some(a => a.id === this.localMetadata().albumId));
  readonly unavailable = computed(() => {
    const m = this.localMetadata();
    return (!!m.albumId && !this.albumsBusy() && !this.albumError() && !this.selectedAlbumAvailable()) ||
      (!this.peopleBusy() && !this.peopleError() && this.personMissing());
  });
  readonly discoveryBlocked = computed(() => {
    const m = this.localMetadata();
    return (!!m.albumId && (this.albumsBusy() || !!this.albumError() || !this.selectedAlbumAvailable())) ||
      (!!this.chosenPeople().length && (this.peopleBusy() || !!this.peopleError() || this.personMissing()));
  });
  readonly hasMetadata = computed(() => {
    const m = this.localMetadata();
    return !!(m.albumId || this.chosenPeople().length || m.city || m.state || m.country || m.excludeTagged);
  });
  /** A closed section still says what it is filtering by. */
  readonly albumSummary = computed(() => {
    const id = this.localMetadata().albumId;
    return id ? this.albums().find(a => a.id === id)?.name ?? 'Saved album' : '';
  });
  readonly peopleSummary = computed(() => {
    const m = this.localMetadata();
    return [m.personIds.length ? `${m.personIds.length} selected` : '',
      m.excludedPersonIds.length ? `${m.excludedPersonIds.length} excluded` : ''].filter(Boolean).join(', ');
  });
  readonly locationSummary = computed(() => {
    const m = this.localMetadata();
    return [m.city, m.state, m.country].filter(Boolean).join(', ');
  });
  readonly supportsMetadata = computed(() => {
    const match = this.store.immichVersion().match(/(\d+)\.(\d+)(?:\.(\d+))?/);
    return !!match && (+match[1] > 3 || (+match[1] === 3 && +match[2] >= 2));
  });

  constructor() {
    effect(() => {
      if (!this.open()) return;
      const available = this.store.keyOwners().map(o => o.key_idx);
      if (this.awaitingLibraries && available.length) {
        const saved = this.store.selectedKeys();
        this.localKeys.set(new Set(saved.length ? saved.filter(i => available.includes(i)) : available));
        this.awaitingLibraries = false;
      }
      this.localKeys();
      this.supportsMetadata();
      untracked(() => this.loadDiscovery());
    });
  }

  /** A cleared number input means no bound. */
  bound(value: unknown): number | null {
    return value === null || value === '' || !Number.isFinite(+(value as number)) ? null : +(value as number);
  }

  setMetadata<K extends keyof MetadataFilter>(field: K, value: MetadataFilter[K]): void {
    this.localMetadata.update(m => ({ ...m, [field]: value }));
  }

  clearMetadata(): void {
    this.localMetadata.set(emptyMetadataFilter());
  }

  clearPeople(): void {
    this.localMetadata.update(m => ({ ...m, personIds: [], excludedPersonIds: [] }));
  }

  /** Add or remove a person in the current mode's list. A person is in one list
   *  at most, so choosing them here takes them out of the other one. */
  togglePerson(id: string): void {
    const [field, other] = this.peopleMode() === 'include'
      ? ['personIds', 'excludedPersonIds'] as const : ['excludedPersonIds', 'personIds'] as const;
    this.localMetadata.update(m => ({ ...m,
      [field]: m[field].includes(id) ? m[field].filter(p => p !== id) : [...m[field], id],
      [other]: m[other].filter(p => p !== id) }));
  }

  personState(id: string): 'included' | 'excluded' | '' {
    const m = this.localMetadata();
    return m.personIds.includes(id) ? 'included' : m.excludedPersonIds.includes(id) ? 'excluded' : '';
  }

  /** Profile picture URLs that failed to load; those owners fall back to the icon. */
  private readonly brokenAvatars = signal<ReadonlySet<string>>(new Set());

  showAvatar(owner: KeyOwner): boolean {
    return !!owner.has_avatar && !this.brokenAvatars().has(this.avatarUrl(owner));
  }

  avatarUrl(owner: KeyOwner): string {
    return this.api.keyOwnerAvatarUrl(owner.key_idx, owner.avatar_version);
  }

  avatarFailed(owner: KeyOwner): void {
    this.brokenAvatars.update(set => new Set(set).add(this.avatarUrl(owner)));
  }

  /** First letter of a name, for the round avatar on a person chip. */
  initial(name: string): string {
    return name.trim().charAt(0) || '?';
  }

  optionLibraries(option: BrowseOption): string {
    return option.key_indices.map(idx => this.store.keyOwners().find(o => o.key_idx === idx)?.name || `Key ${idx + 1}`).join(', ');
  }

  loadDiscovery(): void {
    this.discoveryRequest?.unsubscribe();
    this.albums.set([]);
    this.people.set([]);
    this.albumError.set('');
    this.peopleError.set('');
    this.albumsBusy.set(false);
    this.peopleBusy.set(false);
    if (!this.supportsMetadata() || !this.localKeys().size) return;
    const keys = [...this.localKeys()].sort((a, b) => a - b);
    this.discoveryRequest = new Subscription();
    for (const kind of ['albums', 'people'] as const) {
      const items = kind === 'albums' ? this.albums : this.people;
      const busy = kind === 'albums' ? this.albumsBusy : this.peopleBusy;
      const error = kind === 'albums' ? this.albumError : this.peopleError;
      busy.set(true);
      this.discoveryRequest.add(this.api.browseOptions(kind, keys).subscribe({
        next: data => { items.set(data.items); busy.set(false); },
        error: response => {
          const detail = response.error?.error || 'Check the API keys and try again.';
          error.set(`Could not load ${kind}. ${detail}`);
          busy.set(false);
        },
      }));
    }
  }

  ngOnDestroy(): void { this.discoveryRequest?.unsubscribe(); }

  // --- add by link / ID ---
  addInput = signal('');
  addBusy = signal(false);
  addMsg = signal('');

  // --- per-key (per-user) library selection ---
  localKeys = signal<Set<number>>(new Set());

  show(): void {
    this.localTab.set(this.store.media());
    this.localVideoGb.set(this.store.videoMinGb());
    this.localPhotoMb.set(this.store.photoMinMb());
    this.localPhotoMaxMb.set(this.store.photoMaxMb());
    this.localMinMp.set(this.store.photoMinMp());
    this.localMaxMp.set(this.store.photoMaxMp());
    this.localJxlLossless.set(this.store.jxlLosslessOnly());
    this.localDateFrom.set(this.store.captureDateFrom());
    this.localDateTo.set(this.store.captureDateTo());
    this.localTimezone.set(this.store.captureTimezone());
    this.dateError.set('');
    const metadata = this.store.metadata();
    this.localMetadata.set({ ...metadata, personIds: [...metadata.personIds],
      excludedPersonIds: [...metadata.excludedPersonIds] });
    // With only excluded people saved, a click on one of them should clear it.
    this.peopleMode.set(metadata.excludedPersonIds.length && !metadata.personIds.length ? 'exclude' : 'include');
    this.albumSearch.set('');
    this.peopleSearch.set('');
    const sel = this.store.selectedKeys();
    const all = this.store.keyOwners().map(o => o.key_idx);
    this.awaitingLibraries = !all.length;
    this.localKeys.set(new Set(sel.length ? sel.filter(i => all.includes(i)) : all));  // empty stored = all
    this.addInput.set('');
    this.addMsg.set('');
    this.open.set(true);
  }

  keyChecked(idx: number): boolean { return this.localKeys().has(idx); }

  toggleKey(idx: number): void {
    this.localKeys.update(s => {
      const n = new Set(s);
      n.has(idx) ? n.delete(idx) : n.add(idx);
      return n;
    });
  }

  hide(): void {
    this.discoveryRequest?.unsubscribe();
    this.albumsBusy.set(false);
    this.peopleBusy.set(false);
    this.open.set(false);
  }

  clearDates(): void {
    this.localDateFrom.set('');
    this.localDateTo.set('');
    this.dateError.set('');
  }

  /** Resolve the pasted Immich URLs / `/photos/<id>` / bare ids and add the
   *  matching assets to the list, pre-selected. Closes the dialog only when
   *  everything resolved, so unresolved inputs stay visible for fixing. */
  addByLink(): void {
    const items = this.addInput().split(/[\s,]+/).map(s => s.trim()).filter(Boolean);
    if (!items.length || this.addBusy()) return;
    this.addBusy.set(true);
    this.addMsg.set('Resolving…');
    this.api.resolve(items).subscribe({
      next: res => {
        this.addBusy.set(false);
        this.store.addResolved(res.assets);
        const ok = res.assets.length, bad = res.errors.length;
        if (ok && !bad) {
          this.addInput.set('');
          this.hide();
        } else if (ok) {
          this.addInput.set('');
          this.addMsg.set(`Added ${ok}; ${bad} not found.`);
        } else {
          this.addMsg.set(bad ? `None found (${bad} input${bad > 1 ? 's' : ''} failed).` : 'Nothing to add.');
        }
      },
      error: () => { this.addBusy.set(false); this.addMsg.set('Failed to resolve.'); },
    });
  }

  onApply(): void {
    if (this.localTab() === 'link') { this.addByLink(); return; }
    if (this.rangeError() || !this.localKeys().size || (this.hasMetadata() &&
        (!this.supportsMetadata() || this.discoveryBlocked()))) return;
    if (this.localDateFrom() && this.localDateTo()
        && this.localDateFrom() > this.localDateTo()) {
      this.dateError.set('The start date must not be after the end date.');
      return;
    }
    const metadata = this.localMetadata();
    this.store.metadata.set({ ...metadata, city: metadata.city.trim(),
      state: metadata.state.trim(), country: metadata.country.trim() });
    this.store.media.set(this.localTab() as MediaType);
    this.store.videoMinGb.set(this.localVideoGb());
    this.store.photoMinMb.set(this.localPhotoMb());
    this.store.photoMaxMb.set(this.localPhotoMaxMb());
    this.store.photoMinMp.set(this.localMinMp());
    this.store.photoMaxMp.set(this.localMaxMp());
    this.store.jxlLosslessOnly.set(this.localJxlLossless());
    // Format counts come from the scan, so a choice from the last scan may not apply.
    this.store.formatFilter.set([]);
    this.store.captureDateFrom.set(this.localDateFrom());
    this.store.captureDateTo.set(this.localDateTo());
    this.store.captureTimezone.set(this.localTimezone());
    // Store all-selected (or none) as [] meaning "scan all keys".
    const owners = this.store.keyOwners();
    const chosen = owners.map(o => o.key_idx).filter(i => this.localKeys().has(i));
    this.store.selectedKeys.set(chosen.length === owners.length ? [] : chosen);
    this.store.saveBrowse();
    this.store.page.set(1);
    this.store.clearSelection();
    this.hide();
    this.apply.emit();
  }

  clearHistory(): void {
    const n = Object.keys(this.store.processed()).length;
    if (!n) return;
    if (!confirm(`Really clear the processing history (${n} files)?`)) return;
    this.store.clearProcessed();
  }

  @HostListener('document:keydown.escape')
  onEscape(): void {
    if (this.open()) this.hide();
  }
}
