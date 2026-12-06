import { CardParserService } from '@/application/services/CardParserService';

const note = (...cardBlocks: string[]) =>
	['---', 'deck: D', 'cards:', ...cardBlocks, '---', '', 'body'].join('\n');

const block = (extra: string[] = []) => [
	'  - model: Basic',
	'    Front: q',
	'    Back: a',
	...extra.map((l) => `    ${l}`),
];

describe('CardParserService.parseCards: YAML 1.2 AST parsing and anki ids', () => {
	it('reads numeric ids from the anki mapping', () => {
		const text = note(...block(['anki:', '  nid: 1762277751241', '  cid: 1762277751999']));
		const { ranges } = CardParserService.parseCards(text);
		expect(ranges).toHaveLength(1);
		expect(ranges[0]).toMatchObject({ nid: 1762277751241, cid: 1762277751999 });
	});

	it('reads single- and double-quoted string ids from the anki mapping', () => {
		const text = note(...block(['anki:', "  nid: '1762277751241'", '  cid: "42"']));
		const { ranges } = CardParserService.parseCards(text);
		expect(ranges[0].nid).toBe(1762277751241);
		expect(ranges[0].cid).toBe(42);
	});

	it('parses multiple cards with independent ids and ranges', () => {
		const text = note(
			...block(['anki:', '  nid: 1', '  cid: 2']),
			...block(['anki:', '  nid: 3', '  cid: 4']),
		);

		const { ranges, hasCards } = CardParserService.parseCards(text);

		expect(hasCards).toBe(true);
		expect(ranges.map((r) => [r.nid, r.cid])).toEqual([
			[1, 2],
			[3, 4],
		]);
		expect(ranges.map((r) => r.index)).toEqual([0, 1]);
	});

	it('survives column-0 comments before, between, and inside cards', () => {
		const text = [
			'---',
			'arete: true',
			'deck: Biology',
			'cards:',
			'# section header comment at column 0',
			'  - Front: Q1',
			'# inline comment inside card 1 at column 0',
			'    Back: A1',
			'    anki:',
			"      nid: '101'",
			'# comment between cards at column 0',
			'  - Front: Q2',
			'    Back: A2',
			'    anki:',
			"      nid: '202'",
			'---',
		].join('\n');

		const { ranges, hasCards } = CardParserService.parseCards(text);
		expect(hasCards).toBe(true);
		expect(ranges).toHaveLength(2);
		expect(ranges[0]).toMatchObject({ startLine: 5, endLine: 9, nid: 101 });
		expect(ranges[1]).toMatchObject({ startLine: 11, endLine: 14, nid: 202 });
	});

	it('handles UTF-8 BOM, CRLF line endings, trailing spaces on ---, and flow cards', () => {
		const text = [
			'\uFEFF---  ',
			'arete: true',
			'cards:',
			'  - { Front: Q1, anki: { nid: 11, cid: 22 } }',
			'  - &c2',
			'    Front: Q2',
			'    anki:',
			"      nid: '33'",
			'---   ',
			'body',
		].join('\r\n');

		const { ranges, frontmatterEndLine, hasCards } = CardParserService.parseCards(text);
		expect(hasCards).toBe(true);
		expect(frontmatterEndLine).toBe(8);
		expect(ranges).toHaveLength(2);
		expect(ranges[0]).toMatchObject({ startLine: 3, endLine: 3, nid: 11, cid: 22 });
		expect(ranges[1]).toMatchObject({ startLine: 4, endLine: 7, nid: 33 });
	});

	it('ignores notes with explicit arete: false or non-mapping cards lists', () => {
		expect(
			CardParserService.parseCards('---\narete: false\ncards:\n  - Front: Q\n---\n').hasCards,
		).toBe(false);
		expect(CardParserService.parseCards('---\ncards:\n  - ace\n  - king\n---\n').hasCards).toBe(
			false,
		);
	});

	it('gives a card with syntax error in its YAML no ids while keeping intact cards', () => {
		const text = note(
			...block(['anki:', '  nid: 101']),
			...block(['Front: [unclosed', 'anki:', "  nid: '202'"]),
		);

		const { ranges } = CardParserService.parseCards(text);

		expect(ranges.length).toBeGreaterThanOrEqual(1);
		expect(ranges[0].nid).toBe(101);
		if (ranges[1]) {
			expect([ranges[1].nid, ranges[1].cid]).toEqual([null, null]);
		}
	});

	it.each([
		['an object without anki', []],
		['a flat nid beside the fields', ['nid: 7', 'cid: 8']],
		['anki set to null', ['anki: null']],
		['anki set to a string', ['anki: x']],
		['anki set to a list', ['anki: [7, 8]']],
		['anki set to an empty mapping', ['anki: {}']],
	])('gives no ids when card has %s', (_name, extra) => {
		const text = note(...block(extra));
		const { ranges } = CardParserService.parseCards(text);
		expect([ranges[0].nid, ranges[0].cid]).toEqual([null, null]);
	});

	it('reads the id the mapping has and leaves the one it lacks null', () => {
		const text = note(...block(['anki:', '  nid: 5']));
		const { ranges } = CardParserService.parseCards(text);
		expect([ranges[0].nid, ranges[0].cid]).toEqual([5, null]);
	});

	it.each([
		['a word', 'abc'],
		['a mapping', '{}'],
		['a fraction', '1.5'],
		['a negative number as text', "'-3'"],
		['a number past the safe integer range', String(2 ** 60)],
	])('gives no id for %s', (_name, raw) => {
		const text = note(...block(['anki:', `  nid: ${raw}`, `  cid: ${raw}`]));
		const { ranges } = CardParserService.parseCards(text);
		expect([ranges[0].nid, ranges[0].cid]).toEqual([null, null]);
	});

	it('ends a card at the last non-blank line before the next card', () => {
		const text = note(...block(['anki:', '  nid: 1']), '', ...block());
		const lines = text.split('\n');

		const { ranges } = CardParserService.parseCards(text);

		expect(ranges).toHaveLength(2);
		expect(lines[ranges[0].endLine]).toBe('      nid: 1');
		expect(lines[ranges[1].startLine]).toBe('  - model: Basic');
	});
});
