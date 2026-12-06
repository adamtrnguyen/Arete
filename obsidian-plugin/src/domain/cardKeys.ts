/**
 * Structural metadata keys on a card entry in frontmatter, matching Python's `ARETE_CARD_KEYS`.
 * Every other scalar key is a card content field (e.g. Front, Back, Text).
 */
const RESERVED_CARD_KEYS: ReadonlySet<string> = new Set([
	'id',
	'model',
	'deck',
	'tags',
	'anki',
	'deps',
	'__line__',
]);

export function isReservedCardKey(key: string): boolean {
	return RESERVED_CARD_KEYS.has(key) || key.startsWith('__');
}
