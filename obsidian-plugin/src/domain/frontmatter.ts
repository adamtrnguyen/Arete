/**
 * Pure YAML frontmatter boundary and scalar utilities shared across the plugin.
 *
 * Mirrors Python's `split_frontmatter` / `frontmatter_slice` rules:
 * - Strips an optional leading UTF-8 BOM without losing it on write-back.
 * - Requires the opening `---` at line 0, column 0 (optional trailing spaces/tabs).
 * - Requires the closing `---` at column 0 so an indented `---` inside a `|-`
 *   block scalar never terminates frontmatter early.
 * - Preserves exact CRLF / LF line endings and byte offsets for AST range mapping.
 */

export interface ClosedFrontmatter {
	status: 'closed';
	bom: string;
	eol: '\n' | '\r\n';
	openLine: string;
	closeLine: string;
	/** Character offset where raw YAML starts in the original document string. */
	contentStart: number;
	/** Character offset where raw YAML ends (start of the closing `---` line). */
	contentEnd: number;
	/** 0-based line index of the closing `---` line. */
	endLine: number;
	/** Raw YAML slice `doc.slice(contentStart, contentEnd)`. */
	raw: string;
	/** Everything after the closing `---` line (including its trailing newline if present). */
	afterClose: string;
}

export interface UnclosedFrontmatter {
	status: 'unclosed';
	bom: string;
	eol: '\n' | '\r\n';
	openLine: string;
	/** Character offset where raw YAML starts in the original document string. */
	contentStart: number;
	/** Raw YAML slice from after opening `---` to EOF. */
	raw: string;
}

export type FrontmatterSplit = ClosedFrontmatter | UnclosedFrontmatter;

/**
 * Split a Markdown document into frontmatter boundaries without regexes or copies.
 * Returns `null` when line 0 is not an opening `---` delimiter.
 */
export function splitFrontmatter(text: string): FrontmatterSplit | null {
	const bom = text.startsWith('\uFEFF') ? '\uFEFF' : '';
	const start = bom.length;
	const firstNl = text.indexOf('\n', start);
	const firstLineEnd = firstNl === -1 ? text.length : firstNl;
	const hasCr = firstLineEnd > start && text.charCodeAt(firstLineEnd - 1) === 13;
	const openLine = text.slice(start, hasCr ? firstLineEnd - 1 : firstLineEnd);
	if (openLine.trimEnd() !== '---') {
		return null;
	}

	const eol: '\n' | '\r\n' = hasCr ? '\r\n' : '\n';
	if (firstNl === -1) {
		return {
			status: 'unclosed',
			bom,
			eol,
			openLine,
			contentStart: text.length,
			raw: '',
		};
	}

	const contentStart = firstNl + 1;
	let pos = contentStart;
	let lineIdx = 1;
	while (pos <= text.length) {
		const nl = text.indexOf('\n', pos);
		const lineEnd = nl === -1 ? text.length : nl;
		const lineHasCr = lineEnd > pos && text.charCodeAt(lineEnd - 1) === 13;
		const lineText = text.slice(pos, lineHasCr ? lineEnd - 1 : lineEnd);
		if (lineText.trimEnd() === '---') {
			return {
				status: 'closed',
				bom,
				eol,
				openLine,
				closeLine: lineText,
				contentStart,
				contentEnd: pos,
				endLine: lineIdx,
				raw: text.slice(contentStart, pos),
				afterClose: text.slice(lineHasCr ? lineEnd - 1 : lineEnd),
			};
		}
		if (nl === -1) break;
		pos = nl + 1;
		lineIdx++;
	}

	return {
		status: 'unclosed',
		bom,
		eol,
		openLine,
		contentStart,
		raw: text.slice(contentStart),
	};
}

/**
 * Parse an Anki note/card ID strictly from YAML (safe non-negative integer or digit string).
 */
export function parseAnkiId(raw: unknown): number | null {
	if (typeof raw === 'number') {
		return Number.isSafeInteger(raw) && raw >= 0 ? raw : null;
	}
	if (typeof raw === 'string') {
		const trimmed = raw.trim();
		if (/^\d+$/.test(trimmed)) {
			const parsed = Number(trimmed);
			return Number.isSafeInteger(parsed) ? parsed : null;
		}
	}
	return null;
}

/**
 * Format a YAML scalar card field to the exact string Anki / Python expects.
 * Converts `Date` objects (produced by Obsidian's `js-yaml` metadata cache for ISO dates)
 * to `YYYY-MM-DD` when UTC midnight, matching Python's `str(date)` / YAML 1.2 strings.
 * Returns `null` for nullish or non-scalar (mapping/sequence) values.
 */
export function formatYamlScalar(value: unknown): string | null {
	if (value === null || value === undefined) return null;
	if (value instanceof Date) {
		if (Number.isNaN(value.getTime())) return null;
		const isUtcMidnight =
			value.getUTCHours() === 0 &&
			value.getUTCMinutes() === 0 &&
			value.getUTCSeconds() === 0 &&
			value.getUTCMilliseconds() === 0;
		return isUtcMidnight ? value.toISOString().slice(0, 10) : value.toISOString();
	}
	if (typeof value === 'object') return null;
	if (typeof value === 'string' || typeof value === 'number' || typeof value === 'boolean') {
		return String(value);
	}
	return null;
}

/**
 * Normalize a `deps.requires` or `deps.related` YAML value into a string list.
 * Accepts both lists (`[Algebra, Calculus]`) and scalar refs (`Algebra`), matching
 * Python's `graph_resolver._as_refs`.
 */
export function normalizeDepRefs(raw: unknown): string[] {
	if (raw === null || raw === undefined) return [];
	const items = Array.isArray(raw) ? raw : [raw];
	const refs: string[] = [];
	for (const item of items) {
		if (typeof item === 'string' || typeof item === 'number') {
			const s = String(item);
			if (s.length > 0) refs.push(s);
		}
	}
	return refs;
}
