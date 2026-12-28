import { provideHttpClient } from '@angular/common/http';
import { TestBed } from '@angular/core/testing';
import { JobPublic } from '../../models/api.models';
import { StoreService } from '../../services/store.service';
import { ReviewModalComponent } from './review-modal';

describe('JPEG XL review', () => {
  it('labels the encoded format and lossless mode instead of a savings target', () => {
    TestBed.configureTestingModule({
      imports: [ReviewModalComponent], providers: [provideHttpClient()],
    });
    const fixture = TestBed.createComponent(ReviewModalComponent);
    const store = TestBed.inject(StoreService);
    store.jobs.set({ photo: {
      id: 'photo', name: 'photo.jpg', media: 'image', status: 'review', codec: 'JPEG',
      new_codec: 'JPEG XL', photo_format: 'jxl', old_size: 1000, new_size: 750,
    } as JobPublic });
    fixture.componentInstance.show('photo');
    fixture.detectChanges();
    const element: HTMLElement = fixture.nativeElement;
    expect(element.textContent).toContain('JPEG → JPEG XL · .jxl');
    expect(element.textContent).toContain('Lossless JPEG reconstruction · effort 7');
    expect(element.textContent).not.toContain('Target savings');
    expect(element.querySelector('img[data-role="result"]')!.getAttribute('src')).toBe('/api/preview/photo');
  });

  it('does not promise JPEG reconstruction for a converted TIFF', () => {
    TestBed.configureTestingModule({
      imports: [ReviewModalComponent], providers: [provideHttpClient()],
    });
    const fixture = TestBed.createComponent(ReviewModalComponent);
    TestBed.inject(StoreService).jobs.set({ photo: {
      id: 'photo', name: 'scan.tif', media: 'image', status: 'review', codec: 'TIF',
      new_codec: 'JPEG XL', photo_format: 'jxl', old_size: 1000, new_size: 750,
    } as JobPublic });
    fixture.componentInstance.show('photo');
    fixture.detectChanges();
    const element: HTMLElement = fixture.nativeElement;
    expect(element.textContent).toContain('TIF → JPEG XL · .jxl');
    expect(element.textContent).toContain('Lossless JPEG XL');
    expect(element.textContent).not.toContain('Lossless JPEG reconstruction');
  });

  it('labels a JPEG the megapixel cap re-encoded from pixels as lossless JPEG XL', () => {
    TestBed.configureTestingModule({
      imports: [ReviewModalComponent], providers: [provideHttpClient()],
    });
    const fixture = TestBed.createComponent(ReviewModalComponent);
    TestBed.inject(StoreService).jobs.set({ photo: {
      id: 'photo', name: 'big.jpg', media: 'image', status: 'review', codec: 'JPG',
      new_codec: 'JPEG XL', photo_format: 'jxl', pixel_path: true, old_size: 1000, new_size: 750,
    } as JobPublic });
    fixture.componentInstance.show('photo');
    fixture.detectChanges();
    const element: HTMLElement = fixture.nativeElement;
    expect(element.textContent).toContain('Lossless JPEG XL');
    expect(element.textContent).not.toContain('Lossless JPEG reconstruction');
  });

  it('says what happens to the motion video of a live photo', () => {
    TestBed.configureTestingModule({
      imports: [ReviewModalComponent], providers: [provideHttpClient()],
    });
    const fixture = TestBed.createComponent(ReviewModalComponent);
    TestBed.inject(StoreService).jobs.set({ photo: {
      id: 'photo', name: 'MVIMG.jpg', media: 'image', status: 'review', codec: 'JPG',
      new_codec: 'JPEG XL', photo_format: 'jxl', old_size: 1000, new_size: 750,
      motion_note: 'Motion video removed (setting: Remove)',
    } as JobPublic });
    fixture.componentInstance.show('photo');
    fixture.detectChanges();
    expect((fixture.nativeElement as HTMLElement).textContent)
      .toContain('Motion video removed (setting: Remove)');
  });

  it.each([false, true])('plays the recompressed motion video when still_kept is %s', still_kept => {
    TestBed.configureTestingModule({
      imports: [ReviewModalComponent], providers: [provideHttpClient()],
    });
    const fixture = TestBed.createComponent(ReviewModalComponent);
    const mb = 1024 * 1024;
    TestBed.inject(StoreService).jobs.set({ photo: {
      id: 'photo', name: 'PXL.jpg', media: 'image', status: 'review', codec: 'JPG',
      new_codec: 'JPEG XL', photo_format: 'jxl', old_size: 10 * mb, new_size: 9 * mb,
      still_kept, video_old_size: 8 * mb, video_new_size: 2 * mb,
    } as JobPublic });
    fixture.componentInstance.show('photo');
    fixture.detectChanges();
    const element: HTMLElement = fixture.nativeElement;
    expect(element.querySelector('video[data-role="motion"]')!.getAttribute('src'))
      .toBe('/api/preview/photo?part=motion');
    expect(element.querySelectorAll('img[data-role="result"]')).toHaveLength(still_kept ? 0 : 1);
    expect(element.textContent).toContain(still_kept ? 'Saves 6.0 MB (−75.0%)' : 'Saves 7.0 MB (−38.9%)');
  });

  it('shows the encoded distance and effort even when the current settings have changed', () => {
    TestBed.configureTestingModule({
      imports: [ReviewModalComponent], providers: [provideHttpClient()],
    });
    const fixture = TestBed.createComponent(ReviewModalComponent);
    const store = TestBed.inject(StoreService);
    store.settings.update(s => ({ ...s, photo_jxl_distance: 0 }));
    store.jobs.set({ photo: {
      id: 'photo', name: 'photo.jpg', media: 'image', status: 'review', codec: 'JPEG',
      new_codec: 'JPEG XL', photo_format: 'jxl', photo_jxl_distance: 1.5, photo_jxl_effort: 9,
      old_size: 1000, new_size: 750,
    } as JobPublic });
    fixture.componentInstance.show('photo');
    fixture.detectChanges();
    const element: HTMLElement = fixture.nativeElement;
    expect(element.textContent).toContain('Lossy JPEG XL · distance 1.5 · effort 9');
    expect(element.textContent).not.toContain('Lossless JPEG reconstruction');
  });
});
