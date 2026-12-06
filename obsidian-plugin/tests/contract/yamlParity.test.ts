/**
 * Cross-runtime YAML 1.2 parity contract tests (Obsidian TS half of `yaml_parity_cases.json`).
 *
 * Python tests run the exact same fixture in `tests/application/utils/test_yaml_parity.py`.
 * Also exercises Obsidian's `js-yaml` metadata cache output (which produces `Date` objects
 * for ISO dates) through `extractCardFields` to guarantee identical rendering.
 */
import * as path from 'path';
import { parseDocument } from 'yaml';
import { CardParserService } from '@/application/services/CardParserService';
import { editFrontmatterText, syncYamlMap } from '@/application/services/FrontmatterService';
import { formatYamlScalar, normalizeDepRefs, splitFrontmatter } from '@/domain/frontmatter';
import {
	extractCardFields,
	parseCardYaml,
} from '@/presentation/views/yamlEditor/cardEditorHelpers';

const realFs = jest.requireActual<typeof import('fs')>('fs');
const jsYaml = jest.requireActual<typeof import('js-yaml')>('js-yaml');

const fixturePath = path.resolve(__dirname, '../../../tests/fixtures/yaml_parity_cases.json');
const fixture = JSON.parse(realFs.readFileSync(fixturePath, 'utf-8')) as {
	scalar_cards: Array<{
		name: string;
		markdown: string;
		expected_front: string;
		expected_back: string;
	}>;
	structural_notes: Array<{
		name: string;
		markdown: string;
		card_count: number;
		nids: number[];
		first_requires: string[];
	}>;
};

describe('Cross-runtime YAML 1.2 parity with Python', () => {
	it.each(fixture.scalar_cards)(
		'$name matches Python across yaml v2 and Obsidian js-yaml metadata cache',
		({ markdown, expected_front, expected_back }) => {
			const split = splitFrontmatter(markdown);
			expect(split?.status).toBe('closed');
			if (!split || split.status !== 'closed') return;

			// 1. yaml v2 AST parse
			const doc = parseDocument(split.raw, { uniqueKeys: true });
			expect(doc.errors).toEqual([]);
			const yamlV2Card = (doc.toJSON() as any).cards[0];
			expect(extractCardFields(yamlV2Card)).toEqual({
				Front: expected_front,
				Back: expected_back,
			});

			// 2. Obsidian metadataCache (js-yaml v4 — turns ISO dates into JS Date objects)
			const jsYamlCard = (jsYaml.load(split.raw) as any).cards[0];
			expect(extractCardFields(jsYamlCard)).toEqual({
				Front: expected_front,
				Back: expected_back,
			});

			// 3. CardParserService locates the card cleanly
			const parsed = CardParserService.parseCards(markdown);
			expect(parsed.hasCards).toBe(true);
			expect(parsed.ranges).toHaveLength(1);
		},
	);

	it.each(fixture.structural_notes)(
		'$name parses ranges, ids, deps, and preserves comments/CRLF on AST edit',
		({ markdown, card_count, nids, first_requires }) => {
			const parsed = CardParserService.parseCards(markdown);
			expect(parsed.hasCards).toBe(true);
			expect(parsed.ranges).toHaveLength(card_count);
			expect(parsed.ranges.map((r) => r.nid)).toEqual(nids);

			const split = splitFrontmatter(markdown)!;
			const doc = parseDocument(split.raw);
			const cards = (doc.toJSON() as any).cards;
			expect(normalizeDepRefs(cards[0]?.deps?.requires)).toEqual(first_requires);

			// Editing card 0 via FrontmatterService preserves BOM, CRLF, comments, and card count.
			const edited = editFrontmatterText(markdown, (d) => {
				const seq: any = d.get('cards', true);
				const first = seq.items[0];
				const next = { ...(first.toJSON() as Record<string, unknown>), Front: 'Edited Q1' };
				syncYamlMap(d, first, next);
				return true;
			});
			expect(edited.startsWith('\uFEFF')).toBe(markdown.startsWith('\uFEFF'));
			expect(edited.includes('\r\n')).toBe(markdown.includes('\r\n'));
			if (markdown.includes('# header comment')) {
				expect(edited).toContain('# header comment');
				expect(edited).toContain('# comment between cards');
			}
			const after = CardParserService.parseCards(edited);
			expect(after.ranges).toHaveLength(card_count);
			expect(after.ranges.map((r) => r.nid)).toEqual(nids);
		},
	);

	it('rejects duplicate keys identically to Python UniqueKeyLoader', () => {
		const errSpy = jest.spyOn(console, 'error').mockImplementation(() => {});
		try {
			expect(parseCardYaml('Front: a\nFront: b\nBack: c')).toBeNull();
			expect(() => editFrontmatterText('---\nFront: a\nFront: b\n---\n', () => true)).toThrow(
				/Invalid YAML/i,
			);
		} finally {
			errSpy.mockRestore();
		}
	});

	it('formats Date objects at UTC midnight as YYYY-MM-DD and full timestamps as ISO', () => {
		expect(formatYamlScalar(new Date('1945-05-08T00:00:00.000Z'))).toBe('1945-05-08');
		expect(formatYamlScalar(new Date('1945-05-08T14:30:00.000Z'))).toBe(
			'1945-05-08T14:30:00.000Z',
		);
		expect(formatYamlScalar(0)).toBe('0');
		expect(formatYamlScalar(false)).toBe('false');
		expect(formatYamlScalar({ nested: true })).toBeNull();
	});
});
