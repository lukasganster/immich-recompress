export const DEFAULT_TAG_NAME = 'Recompressed';
/** Must match backend.immich_api.MAX_TAG_NAME. */
export const MAX_TAG_NAME = 100;

/** "/" separates nested tags, blank levels are dropped. */
function joinLevels(value: string): string {
  return value.split('/').map(part => part.trim()).filter(Boolean).join('/');
}

/** Why the backend would refuse this tag name, '' when it is usable. */
export function tagNameError(value: unknown): string {
  const name = typeof value === 'string' ? joinLevels(value) : '';
  if (!name) return 'Enter a tag name.';
  if ([...name].some(char => char < ' ')) return 'The tag name must not contain control characters.';
  return '';
}

/** A tag name as Immich stores it, '' when it is not usable. */
export function cleanTagName(value: unknown): string {
  return tagNameError(value) ? '' : joinLevels(value as string).slice(0, MAX_TAG_NAME).trim();
}
