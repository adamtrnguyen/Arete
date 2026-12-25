/**
 * Comment- and style-preserving YAML 1.2 frontmatter editing built on `yaml` v2 AST.
 *
 * Replaces `app.fileManager.processFrontMatter()` for Arete mutations so editing a
 * card or graph tag preserves YAML comments, `|-` block scalars, quoting styles,
 * BOM, CRLF/LF line endings, and untouched keys/cards byte-for-byte.
 */

import { App, TFile } from 'obsidian';
import { Document, isMap, isPair, isScalar, isSeq, parseDocument, Scalar, YAMLMap } from 'yaml';
import { formatYamlScalar, splitFrontmatter } from '@/domain/frontmatter';

const PRESERVE_PLAIN_KEYS = new Set(['id', 'nid', 'cid', 'deck', 'model']);

/**
 * Recursively normalize JS `Date` instances (produced by Obsidian's YAML 1.1 `js-yaml`
 * metadata cache for unquoted ISO dates) into YAML 1.2 strings so `yaml` v2 never
 * serializes them as empty `{}` mappings or flags untouched date fields as changed.
 */
function normalizeYamlValue(value: unknown): unknown {
	if (value instanceof Date) {
		return formatYamlScalar(value);
	}
	if (Array.isArray(value)) {
		return value.map((item) => normalizeYamlValue(item));
	}
	if (value !== null && typeof value === 'object') {
		const out: Record<string, unknown> = {};
		for (const [k, v] of Object.entries(value)) {
			out[k] = normalizeYamlValue(v);
		}
		return out;
	}
	return value;
}

/** Whether a card field string should use `|-` literal block style (matches Python `_LiteralDumper`). */
function shouldUseBlockScalar(value: string): boolean {
	return (
		value.includes('\n') || value.includes('\\') || value.includes('$') || value.includes('{{')
	);
}

function deepEqual(a: unknown, b: unknown): boolean {
	if (Object.is(a, b)) return true;
	if (a instanceof Date && b instanceof Date) return a.getTime() === b.getTime();
	if (a === null || b === null || typeof a !== 'object' || typeof b !== 'object') return false;
	if (Array.isArray(a) || Array.isArray(b)) {
		if (!Array.isArray(a) || !Array.isArray(b) || a.length !== b.length) return false;
		return a.every((item, i) => deepEqual(item, b[i]));
	}
	const keysA = Object.keys(a);
	const keysB = Object.keys(b);
	if (keysA.length !== keysB.length) return false;
	return keysA.every(
		(k) =>
			Object.prototype.hasOwnProperty.call(b, k) &&
			deepEqual((a as Record<string, unknown>)[k], (b as Record<string, unknown>)[k]),
	);
}

/**
 * Create a `yaml` AST node with `|-` block scalar style applied to multiline / LaTeX / cloze
 * string values, keeping metadata keys (`id`, `deck`, `model`, `nid`, `cid`) single-line.
 */
export function createStyledYamlNode(doc: Document, value: unknown, parentKey?: string): unknown {
	const node = doc.createNode(normalizeYamlValue(value));
	applyBlockScalarStyle(node, parentKey);
	return node;
}

function applyBlockScalarStyle(node: unknown, parentKey?: string): void {
	if (isScalar(node)) {
		if (
			typeof node.value === 'string' &&
			(!parentKey || !PRESERVE_PLAIN_KEYS.has(parentKey)) &&
			shouldUseBlockScalar(node.value)
		) {
			node.type = Scalar.BLOCK_LITERAL;
		}
		return;
	}
	if (isMap(node)) {
		for (const item of node.items) {
			if (!isPair(item)) continue;
			const key = isScalar(item.key) ? String(item.key.value) : undefined;
			applyBlockScalarStyle(item.value, key);
		}
		return;
	}
	if (isSeq(node)) {
		for (const item of node.items) {
			applyBlockScalarStyle(item, parentKey);
		}
	}
}

function preserveScalarPresentation(
	existingValue: unknown,
	nextNode: unknown,
	key: string,
	nextVal: unknown,
): void {
	if (!isScalar(existingValue) || !isScalar(nextNode)) return;
	if (typeof nextVal === 'string') {
		if (existingValue.type === Scalar.BLOCK_LITERAL && !PRESERVE_PLAIN_KEYS.has(key)) {
			nextNode.type = Scalar.BLOCK_LITERAL;
		} else if (
			!shouldUseBlockScalar(nextVal) &&
			(existingValue.type === Scalar.QUOTE_SINGLE ||
				existingValue.type === Scalar.QUOTE_DOUBLE)
		) {
			nextNode.type = existingValue.type;
		}
	}
	if (existingValue.comment) nextNode.comment = existingValue.comment;
}

function updateExistingPair(
	doc: Document,
	existingPair: { value: unknown },
	key: string,
	nextVal: unknown,
): void {
	const currentVal =
		existingPair.value && typeof (existingPair.value as any).toJSON === 'function'
			? (existingPair.value as any).toJSON()
			: existingPair.value;
	if (deepEqual(currentVal, nextVal)) return;

	if (
		isMap(existingPair.value) &&
		nextVal !== null &&
		typeof nextVal === 'object' &&
		!Array.isArray(nextVal)
	) {
		syncYamlMap(doc, existingPair.value, nextVal as Record<string, unknown>);
		return;
	}
	const nextNode = createStyledYamlNode(doc, nextVal, key);
	preserveScalarPresentation(existingPair.value, nextNode, key, nextVal);
	existingPair.value = nextNode;
}

/**
 * Update a `YAMLMap` node in place from `nextData` so untouched keys keep their exact
 * AST nodes (comments, quoting style, block scalar chomping) intact.
 */
export function syncYamlMap(
	doc: Document,
	mapNode: YAMLMap,
	nextData: Record<string, unknown>,
): void {
	const nextKeys = new Set(Object.keys(nextData));

	// Remove deleted keys.
	for (let i = mapNode.items.length - 1; i >= 0; i--) {
		const pair = mapNode.items[i];
		if (!isPair(pair) || !isScalar(pair.key)) continue;
		const key = String(pair.key.value);
		if (!nextKeys.has(key)) {
			mapNode.items.splice(i, 1);
		}
	}

	// Update changed keys in place and append new keys.
	for (const [key, rawNextVal] of Object.entries(nextData)) {
		const nextVal = normalizeYamlValue(rawNextVal);
		const existingPair = mapNode.items.find(
			(item) => isPair(item) && isScalar(item.key) && String(item.key.value) === key,
		);
		if (existingPair && isPair(existingPair)) {
			updateExistingPair(doc, existingPair, key, nextVal);
		} else {
			mapNode.set(key, createStyledYamlNode(doc, nextVal, key));
		}
	}
}

function parseFrontmatterDocument(raw: string | null): Document {
	if (raw === null) {
		return new Document({});
	}
	const doc: Document = parseDocument(raw, {
		keepSourceTokens: false,
		prettyErrors: false,
		uniqueKeys: true,
	});
	if (doc.errors.length > 0) {
		throw new Error(`Invalid YAML frontmatter: ${doc.errors[0].message}`);
	}
	if (doc.contents === null) {
		doc.contents = doc.createNode({});
	} else if (!isMap(doc.contents)) {
		throw new Error('Frontmatter must be a YAML mapping.');
	}
	return doc;
}

function serializeFrontmatterDocument(doc: Document): string {
	let serialized = doc.toString({ lineWidth: 0, indent: 2 });
	// `yaml` emits "{}\n" for an empty mapping; keep empty frontmatter cleanly empty.
	if (serialized.trim() === '{}') {
		serialized = '';
	}
	if (serialized.length > 0 && !serialized.endsWith('\n')) {
		serialized += '\n';
	}
	// Safety round-trip verification before touching the file.
	if (serialized.length > 0) {
		const check = parseDocument(serialized, {
			keepSourceTokens: false,
			prettyErrors: false,
			uniqueKeys: true,
		});
		if (check.errors.length > 0) {
			throw new Error(`Refused to write invalid YAML: ${check.errors[0].message}`);
		}
	}
	return serialized;
}

/**
 * Pure AST frontmatter edit over raw Markdown text.
 *
 * Returns `content` unchanged when `mutate` returns `false`. Throws on unclosed or
 * syntactically invalid frontmatter rather than silently overwriting broken YAML.
 */
export function editFrontmatterText(
	content: string,
	mutate: (doc: Document) => boolean | void,
): string {
	const split = splitFrontmatter(content);
	if (split?.status === 'unclosed') {
		throw new Error('Frontmatter is not closed with ---.');
	}

	const eol: '\n' | '\r\n' = split ? split.eol : content.includes('\r\n') ? '\r\n' : '\n';
	const bom = split ? split.bom : content.startsWith('\uFEFF') ? '\uFEFF' : '';
	const doc = parseFrontmatterDocument(split === null ? null : split.raw);

	if (mutate(doc) === false) {
		return content;
	}

	const serialized = serializeFrontmatterDocument(doc);
	const serializedWithEol = eol === '\r\n' ? serialized.replace(/\r?\n/g, '\r\n') : serialized;

	if (split === null) {
		const body = bom ? content.slice(bom.length) : content;
		return `${bom}---${eol}${serializedWithEol}---${eol}${body}`;
	}

	return `${split.bom}${split.openLine}${split.eol}${serializedWithEol}${split.closeLine}${split.afterClose}`;
}

/**
 * Atomically edit a note's YAML frontmatter via Obsidian's `vault.process` while
 * preserving YAML comments, block scalars, quoting styles, and line endings.
 */
export async function editFrontmatter(
	app: App,
	file: TFile,
	mutate: (doc: Document) => boolean | void,
): Promise<void> {
	await app.vault.process(file, (content) => editFrontmatterText(content, mutate));
}
