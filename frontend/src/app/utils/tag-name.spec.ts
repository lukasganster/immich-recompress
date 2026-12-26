import { cleanTagName, MAX_TAG_NAME, tagNameError } from './tag-name';

describe('cleanTagName', () => {
  it('matches how Immich stores tag names', () => {
    expect(cleanTagName(' Recompressed ')).toBe('Recompressed');
    expect(cleanTagName('/Media // Small/')).toBe('Media/Small');
    expect(cleanTagName('x'.repeat(200))).toHaveLength(MAX_TAG_NAME);
  });

  it('returns nothing for unusable values', () => {
    for (const value of [undefined, null, 5, '', '  ', ' / ', 'a\tb', 'Media/a\u0007b']) expect(cleanTagName(value)).toBe('');
  });

  it('refuses control characters like the backend, but not around a name', () => {
    for (const value of ['a\tb', 'a\nb', 'Media/a\u0007b', 'a\u001fb']) {
      expect(tagNameError(value)).toBe('The tag name must not contain control characters.');
    }
    for (const value of ['', ' / ', '\t']) expect(tagNameError(value)).toBe('Enter a tag name.');
    for (const value of ['\tSmall\t', 'Media\t/ Small', 'Größe 1']) expect(tagNameError(value)).toBe('');
    expect(cleanTagName('\tMedia\t/Small')).toBe('Media/Small');
  });
});
