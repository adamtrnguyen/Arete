import { isSeq, parseDocument, YAMLSeq } from 'yaml';
import {
	createStyledYamlNode,
	editFrontmatterText,
	syncYamlMap,
} from '@/application/services/FrontmatterService';
import { splitFrontmatter } from '@/domain/frontmatter';

describe('FrontmatterService', () => {
	it('returns content byte-for-byte unchanged when mutate returns false', () => {
		const original = '\uFEFF---\r\n# keep\r\narete: true\r\n---\r\nbody\r\n';
		expect(editFrontmatterText(original, () => false)).toBe(original);
	});

	it('creates frontmatter on a plain note while preserving BOM, CRLF, and body', () => {
		const plain = '\uFEFF# Heading\r\nBody line\r\n';
		const updated = editFrontmatterText(plain, (doc) => {
			doc.set('arete', true);
			const seq = new YAMLSeq();
			seq.items.push(createStyledYamlNode(doc, { model: 'Basic', Front: 'Q', Back: 'A' }));
			doc.set('cards', seq);
			return true;
		});

		expect(updated.startsWith('\uFEFF---\r\n')).toBe(true);
		expect(updated.endsWith('---\r\n# Heading\r\nBody line\r\n')).toBe(true);
		const split = splitFrontmatter(updated);
		expect(split?.status).toBe('closed');
		if (split?.status === 'closed') {
			expect(parseDocument(split.raw).toJSON()).toEqual({
				arete: true,
				cards: [{ model: 'Basic', Front: 'Q', Back: 'A' }],
			});
		}
	});

	it('refuses to edit unclosed or syntactically invalid frontmatter', () => {
		expect(() => editFrontmatterText('---\narete: true\ncards:\n', () => true)).toThrow(
			/not closed/i,
		);
		expect(() => editFrontmatterText('---\nbad: [unclosed\n---\n', () => true)).toThrow(
			/Invalid YAML/i,
		);
	});

	it('preserves comments, single-quoted NIDs, and |- block scalars across edits and reorders', () => {
		const note = [
			'---',
			'# file comment',
			'arete: true',
			'deck: Biology::Anatomy',
			'cards:',
			'  # card 1',
			'  - id: arete_1  # inline',
			'    Front: |-',
			'      What is $\\alpha$?',
			'    Back: Answer 1',
			'    anki:',
			"      nid: '1001'",
			'  # card 2',
			'  - id: arete_2',
			'    Front: Question 2',
			'    Back: Answer 2',
			'---',
			'Body',
		].join('\n');

		// Edit card 1's Back to a multiline LaTeX string, then reorder cards.
		const edited = editFrontmatterText(note, (doc) => {
			const seq = doc.get('cards', true);
			if (!isSeq(seq)) return false;
			const card0: any = seq.items[0];
			syncYamlMap(doc, card0, {
				...(card0.toJSON() as Record<string, unknown>),
				Back: 'Line 1\nLine 2 $\\beta$',
			});
			const [moved] = seq.items.splice(0, 1);
			seq.items.push(moved);
			return true;
		});

		expect(edited).toContain('# file comment');
		expect(edited).toContain('# inline');
		expect(edited).toContain("nid: '1001'");
		expect(edited).toContain('Back: |-');
		expect(edited).toContain('Line 2 $\\beta$');
		expect(edited).toContain('deck: Biology::Anatomy');
		expect(edited.endsWith('---\nBody')).toBe(true);
		const parsed = parseDocument(splitFrontmatter(edited)!.raw).toJSON() as any;
		expect(parsed.cards.map((c: any) => c.id)).toEqual(['arete_2', 'arete_1']);
	});
});
