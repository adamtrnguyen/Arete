import {
	isMap,
	isPair,
	isScalar,
	isSeq,
	parseDocument,
	type Document,
	type YAMLMap,
	type YAMLSeq,
} from 'yaml';
import { parseAnkiId, splitFrontmatter } from '@/domain/frontmatter';

export type CardFieldRole = 'q' | 'a' | 'deps' | 'meta' | 'field';

interface CardAstSpan {
	kind: 'key' | 'value';
	role: CardFieldRole;
	/** 0-based character offset in the full document string. */
	from: number;
	/** 0-based exclusive end character offset in the full document string. */
	to: number;
}

interface CardRange {
	index: number;
	startLine: number;
	endLine: number;
	nid: number | null;
	cid: number | null;
	spans: CardAstSpan[];
}

export interface ParseResult {
	ranges: CardRange[];
	frontmatterEndLine: number | null;
	hasCards: boolean;
}

/** Shared immutable result for documents with no cards and no closed frontmatter. */
const NO_CARDS_NO_FRONTMATTER: ParseResult = Object.freeze({
	ranges: Object.freeze([]) as unknown as CardRange[],
	frontmatterEndLine: null,
	hasCards: false,
});

/** True when line 0 is a valid YAML frontmatter opening `---` delimiter (with optional BOM/CR). */
export function isOpeningFrontmatterLine(rawLine: string): boolean {
	const line = rawLine.endsWith('\r') ? rawLine.slice(0, -1) : rawLine;
	const stripped = line.startsWith('\uFEFF') ? line.slice(1) : line;
	return stripped.trimEnd() === '---';
}

const KEY_ROLE: Record<string, CardFieldRole> = {
	front: 'q',
	text: 'q',
	back: 'a',
	'back extra': 'a',
	extra: 'a',
	deps: 'deps',
	requires: 'deps',
	related: 'deps',
	id: 'meta',
	anki: 'meta',
	nid: 'meta',
	cid: 'meta',
	model: 'meta',
	deck: 'meta',
	tags: 'meta',
};

function roleForKey(key: string): CardFieldRole {
	return KEY_ROLE[key.toLowerCase()] ?? 'field';
}

function isPotentialCardsTrigger(trimmed: string): boolean {
	// Match unquoted/quoted `cards:`, flow root `{...}`, explicit key `?`, or YAML tags/anchors
	// (`!`, `&`) that can prefix a root flow mapping or `cards` key.
	return (
		/^["']?cards["']?[ \t]*(?::|$)/.test(trimmed) ||
		trimmed.startsWith('{') ||
		trimmed.startsWith('?') ||
		trimmed.startsWith('!') ||
		trimmed.startsWith('&')
	);
}

function buildLineStarts(text: string): number[] {
	const starts = [0];
	for (let i = 0; i < text.length; i++) {
		if (text.charCodeAt(i) === 10) {
			starts.push(i + 1);
		}
	}
	return starts;
}

function offsetToLine(lineStarts: number[], offset: number): number {
	let lo = 0;
	let hi = lineStarts.length - 1;
	while (lo < hi) {
		const mid = (lo + hi + 1) >> 1;
		if (lineStarts[mid] <= offset) lo = mid;
		else hi = mid - 1;
	}
	return lo;
}

function trimTrailingWhitespaceOffset(text: string, start: number, end: number): number {
	let cursor = Math.min(end, text.length);
	while (cursor > start) {
		const code = text.charCodeAt(cursor - 1);
		if (code === 10 || code === 13 || code === 32 || code === 9) {
			cursor--;
		} else {
			break;
		}
	}
	return cursor > start ? cursor - 1 : start;
}

/** Locate the `-` indicator offset for item `idx` when `seq` is a block sequence. */
function seqItemDashOffset(seq: YAMLSeq, idx: number): number | null {
	const srcToken = seq.srcToken as
		| {
				type?: string;
				items?: Array<{ start?: Array<{ type?: string; offset?: number }> }>;
		  }
		| undefined;
	if (srcToken?.type !== 'block-seq') return null;
	const startTokens = srcToken.items?.[idx]?.start;
	if (!startTokens) return null;
	const dash = startTokens.find((t) => t.type === 'seq-item-ind');
	return typeof dash?.offset === 'number' ? dash.offset : null;
}

/** Locate the exclusive end offset of the `:` indicator following a pair's key, if present. */
function pairColonEndOffset(pair: unknown, keyEnd: number, raw: string): number {
	const sep = (pair as { srcToken?: { sep?: Array<{ type?: string; offset?: number }> } })
		.srcToken?.sep;
	if (sep) {
		const colon = sep.find((t) => t.type === 'map-value-ind');
		if (typeof colon?.offset === 'number') {
			return colon.offset + 1;
		}
	}
	if (keyEnd < raw.length && raw.charCodeAt(keyEnd) === 58) {
		return keyEnd + 1;
	}
	return keyEnd;
}

/** Collect exact key/value highlight spans for a card mapping (and nested maps/lists). */
function collectCardSpans(map: YAMLMap, baseOffset: number, raw: string, out: CardAstSpan[]): void {
	for (const pair of map.items) {
		if (!isPair(pair) || !isScalar(pair.key) || !pair.key.range) continue;
		const rawKey = pair.key.value;
		const keyText =
			typeof rawKey === 'string' || typeof rawKey === 'number' || typeof rawKey === 'boolean'
				? String(rawKey)
				: '';
		const role = roleForKey(keyText);
		const keyStart = pair.key.range[0];
		const keyEnd = pairColonEndOffset(pair, pair.key.range[1], raw);
		if (keyEnd > keyStart) {
			out.push({
				kind: 'key',
				role,
				from: baseOffset + keyStart,
				to: baseOffset + keyEnd,
			});
		}
		collectValueSpans(pair.value, role, baseOffset, raw, out);
	}
}

function collectValueSpans(
	node: unknown,
	role: CardFieldRole,
	baseOffset: number,
	raw: string,
	out: CardAstSpan[],
): void {
	if (!node) return;
	if (isMap(node)) {
		collectCardSpans(node, baseOffset, raw, out);
		return;
	}
	if (isSeq(node)) {
		for (const item of node.items) {
			collectValueSpans(item, role, baseOffset, raw, out);
		}
		return;
	}
	if (isScalar(node) && node.range) {
		const [start, valueEnd] = node.range;
		const lastIdx = trimTrailingWhitespaceOffset(raw, start, valueEnd);
		const trimmedEnd = lastIdx + 1;
		if (trimmedEnd > start && raw.slice(start, trimmedEnd).trim().length > 0) {
			out.push({
				kind: 'value',
				role,
				from: baseOffset + start,
				to: baseOffset + trimmedEnd,
			});
		}
	}
}

function hasParseErrorInRange(doc: Document, start: number, end: number): boolean {
	for (const err of doc.errors) {
		const pos = err.pos;
		if (pos && pos[0] >= start && pos[0] < end) {
			return true;
		}
	}
	return false;
}

function extractAnkiIds(card: YAMLMap): { nid: number | null; cid: number | null } {
	const ankiNode = card.get('anki', true);
	if (!isMap(ankiNode)) {
		return { nid: null, cid: null };
	}
	return {
		nid: parseAnkiId(ankiNode.get('nid')),
		cid: parseAnkiId(ankiNode.get('cid')),
	};
}

export class CardParserService {
	/**
	 * Zero-allocation fast path for notes that cannot contain frontmatter cards.
	 *
	 * Returns a final `ParseResult` when the note has no opening `---` frontmatter or
	 * no potential `cards:` key before the closing `---`; returns `null` when full
	 * YAML 1.2 AST parsing (`parseCards`) is required.
	 */
	static noCardsResult(lines: Iterable<string>): ParseResult | null {
		let i = 0;
		let rootIndent = -1;
		for (const rawLine of lines) {
			const line = rawLine.endsWith('\r') ? rawLine.slice(0, -1) : rawLine;
			if (i === 0) {
				if (!isOpeningFrontmatterLine(line)) {
					return NO_CARDS_NO_FRONTMATTER;
				}
			} else if (line.trimEnd() === '---') {
				return { ranges: [], frontmatterEndLine: i, hasCards: false };
			} else {
				const trimmed = line.trimStart();
				if (trimmed.length > 0 && !trimmed.startsWith('#')) {
					const indent = line.length - trimmed.length;
					if (rootIndent === -1) rootIndent = indent;
					if (indent <= rootIndent && isPotentialCardsTrigger(trimmed)) {
						return null;
					}
				}
			}
			i++;
		}
		return NO_CARDS_NO_FRONTMATTER;
	}

	/**
	 * Single-pass line scan for editors that can slice just the frontmatter prefix:
	 * returns either a final `fastResult` when full YAML parsing can be skipped, or the
	 * 0-based closing `---` line index (`null` if frontmatter is unclosed) so callers
	 * can pass only `doc.sliceString(0, closeLineEnd)` to `parseCards`.
	 */
	static scanFrontmatterLines(
		lines: Iterable<string>,
	): { fastResult: ParseResult } | { closeLine: number | null } {
		let i = 0;
		let rootIndent = -1;
		let mayHaveCards = false;
		for (const rawLine of lines) {
			const line = rawLine.endsWith('\r') ? rawLine.slice(0, -1) : rawLine;
			if (i === 0) {
				if (!isOpeningFrontmatterLine(line)) {
					return { fastResult: NO_CARDS_NO_FRONTMATTER };
				}
			} else if (line.trimEnd() === '---') {
				if (mayHaveCards) {
					return { closeLine: i };
				}
				return { fastResult: { ranges: [], frontmatterEndLine: i, hasCards: false } };
			} else if (!mayHaveCards) {
				const trimmed = line.trimStart();
				if (trimmed.length > 0 && !trimmed.startsWith('#')) {
					const indent = line.length - trimmed.length;
					if (rootIndent === -1) rootIndent = indent;
					if (indent <= rootIndent && isPotentialCardsTrigger(trimmed)) {
						mayHaveCards = true;
					}
				}
			}
			i++;
		}
		if (mayHaveCards) {
			return { closeLine: null };
		}
		return { fastResult: NO_CARDS_NO_FRONTMATTER };
	}

	private static hasMisindentedCardsKey(
		doc: ReturnType<typeof parseDocument>,
		cardsPair: unknown,
		lineStarts: number[],
	): boolean {
		if (!isMap(doc.contents) || doc.contents.flow) return false;
		if (!isPair(cardsPair) || !isScalar(cardsPair.key) || !cardsPair.key.range) return false;
		const cardsKeyLine = offsetToLine(lineStarts, cardsPair.key.range[0]);
		return doc.errors.some(
			(e) =>
				e.code === 'BAD_INDENT' &&
				e.pos &&
				offsetToLine(lineStarts, e.pos[0]) === cardsKeyLine,
		);
	}

	private static buildCardRange(
		item: unknown,
		idx: number,
		cardsNode: Parameters<typeof seqItemDashOffset>[0],
		split: NonNullable<ReturnType<typeof splitFrontmatter>>,
		doc: ReturnType<typeof parseDocument>,
		lineStarts: number[],
	): CardRange | null {
		if (!isMap(item) || !item.range) return null;

		const [itemStart, itemValueEnd] = item.range;
		const dashOffset = seqItemDashOffset(cardsNode, idx);
		const startOffset = dashOffset !== null ? Math.min(dashOffset, itemStart) : itemStart;
		const lastContentOffset = trimTrailingWhitespaceOffset(
			split.raw,
			startOffset,
			itemValueEnd,
		);

		const startLine = 1 + offsetToLine(lineStarts, startOffset);
		const endLine = 1 + offsetToLine(lineStarts, lastContentOffset);

		const broken = hasParseErrorInRange(doc, startOffset, itemValueEnd);
		const { nid, cid } = broken ? { nid: null, cid: null } : extractAnkiIds(item);

		const spans: CardAstSpan[] = [];
		collectCardSpans(item, split.contentStart, split.raw, spans);

		return { index: idx, startLine, endLine, nid, cid, spans };
	}

	/**
	 * Parse a document string with `yaml` v2 (`parseDocument`) to locate every card's
	 * exact line range, Anki IDs (`anki.nid`/`anki.cid`), and AST highlight spans.
	 */
	static parseCards(docText: string): ParseResult {
		const split = splitFrontmatter(docText);
		if (!split) {
			return NO_CARDS_NO_FRONTMATTER;
		}

		const frontmatterEndLine = split.status === 'closed' ? split.endLine : null;
		const emptyResult = (): ParseResult =>
			frontmatterEndLine === null
				? NO_CARDS_NO_FRONTMATTER
				: { ranges: [], frontmatterEndLine, hasCards: false };
		if (!split.raw.trim()) {
			return emptyResult();
		}

		const doc = parseDocument(split.raw, {
			keepSourceTokens: true,
			prettyErrors: false,
			uniqueKeys: false,
		});
		if (!isMap(doc.contents)) {
			return emptyResult();
		}

		// Respect explicit `arete: false` (or any non-true `arete:` value).
		if (doc.contents.has('arete') && (doc.contents.get('arete') as unknown) !== true) {
			return emptyResult();
		}

		const cardsPair = doc.contents.items.find(
			(p) => isPair(p) && isScalar(p.key) && p.key.value === 'cards',
		);
		const cardsNode = cardsPair && isPair(cardsPair) ? cardsPair.value : null;
		if (!isSeq(cardsNode) || cardsNode.items.length === 0) {
			return emptyResult();
		}

		const lineStarts = buildLineStarts(split.raw);
		// Reject a misindented nested `cards:` key that `yaml` error-recovered to root.
		if (CardParserService.hasMisindentedCardsKey(doc, cardsPair, lineStarts)) {
			return emptyResult();
		}

		const ranges: CardRange[] = [];
		for (let idx = 0; idx < cardsNode.items.length; idx++) {
			const range = CardParserService.buildCardRange(
				cardsNode.items[idx],
				idx,
				cardsNode,
				split,
				doc,
				lineStarts,
			);
			if (range) ranges.push(range);
		}

		if (ranges.length === 0) {
			return emptyResult();
		}

		return {
			ranges,
			frontmatterEndLine,
			hasCards: true,
		};
	}
}
