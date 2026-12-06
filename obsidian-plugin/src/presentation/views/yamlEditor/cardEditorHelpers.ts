import { Document, isMap, parseDocument } from 'yaml';
import { isReservedCardKey } from '@/domain/cardKeys';
import { formatYamlScalar } from '@/domain/frontmatter';
import { createStyledYamlNode } from '@/application/services/FrontmatterService';

export type CardData = Record<string, any>;

export enum CardEditorViewMode {
	Source = 'source',
	Fields = 'fields',
	Preview = 'preview',
}

export function cloneValue<T>(value: T): T {
	if (Array.isArray(value)) {
		return value.map((item) => cloneValue(item)) as unknown as T;
	}
	if (value && typeof value === 'object') {
		if (value instanceof Date) {
			return new Date(value.getTime()) as unknown as T;
		}
		const copy: Record<string, unknown> = {};
		for (const [k, v] of Object.entries(value)) {
			copy[k] = cloneValue(v);
		}
		return copy as T;
	}
	return value;
}

/** Fit textareas to their content: every clear, then every read, so layout runs once. */
export function fitTextareas(inputs: HTMLTextAreaElement[]): void {
	for (const input of inputs) input.style.removeProperty?.('height');
	const heights = inputs.map((input) => input.scrollHeight);
	inputs.forEach((input, i) => {
		input.style.height = `${heights[i]}px`;
	});
}

export function serializeCardYaml(card: CardData | undefined | null): string {
	if (!card || typeof card !== 'object') return '# No card selected\n';
	const doc = new Document();
	doc.contents = createStyledYamlNode(doc, card) as any;
	return doc.toString({ lineWidth: 0, indent: 2 });
}

export function parseCardYaml(yamlStr: string): CardData | null {
	try {
		const doc = parseDocument(yamlStr, { uniqueKeys: true, prettyErrors: false });
		if (doc.errors.length > 0) {
			console.error('[Arete] Failed to parse card YAML:', doc.errors[0]);
			return null;
		}
		if (!isMap(doc.contents)) {
			return null;
		}
		const raw = doc.toJSON();
		if (raw === null || typeof raw !== 'object' || Array.isArray(raw)) {
			return null;
		}
		return raw as CardData;
	} catch (e) {
		console.error('[Arete] Failed to parse card YAML:', e);
		return null;
	}
}

/** Card keys minus structural keys, formatted as strings matching Python's YAML 1.2 output. */
export function extractCardFields(card: CardData): Record<string, string> {
	const fields: Record<string, string> = {};
	for (const [key, value] of Object.entries(card)) {
		if (isReservedCardKey(key)) continue;
		const formatted = formatYamlScalar(value);
		if (formatted === null) continue;
		fields[key] = formatted;
	}
	return fields;
}
