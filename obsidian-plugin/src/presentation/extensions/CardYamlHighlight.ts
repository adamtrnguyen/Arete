/**
 * Organized highlighting for the `cards:` block of an Arete note in Source mode.
 *
 * Obsidian colors frontmatter as generic YAML: every key one color, every value
 * plain text. This marks what a card author scans for: where each card starts,
 * question vs answer, prerequisites, and the machine-written bookkeeping to skip.
 *
 * Key and value spans come directly from `CardParserService`'s YAML 1.2 AST
 * (`cardRangesField`), so block scalars (`|-`, `|2- # note`), quoted keys, flow
 * syntax, and comments are handled by the YAML parser rather than line regexes.
 */
import { Decoration, DecorationSet, EditorView, ViewPlugin, ViewUpdate } from '@codemirror/view';
import { Range } from '@codemirror/state';
import type { CardFieldRole } from '@/application/services/CardParserService';
import { cardRangesField } from '@/presentation/extensions/CardGutterExtension';

// Inline card syntax inside YAML string values (not YAML syntax itself).
const CLOZE = /\{\{c(\d+)::[\s\S]*?\}\}/g;
const MATH = /\$\$[^$]+\$\$|\$[^$\n]+\$/g;

const band = [
	Decoration.line({ class: 'arete-yaml-card arete-yaml-card-even' }),
	Decoration.line({ class: 'arete-yaml-card arete-yaml-card-odd' }),
];
const cardStart = Decoration.line({ class: 'arete-yaml-card-start' });
const keyMark = (role: CardFieldRole) => Decoration.mark({ class: `arete-yk arete-yk-${role}` });
const valueMark = (role: CardFieldRole) => Decoration.mark({ class: `arete-yv arete-yv-${role}` });
const clozeMark = (n: number) =>
	Decoration.mark({
		class: `arete-yaml-cloze arete-yaml-cloze-${((((n - 1) % 4) + 4) % 4) + 1}`,
	});
const mathMark = Decoration.mark({ class: 'arete-yaml-math' });

function addValueSpanDecorations(
	doc: EditorView['state']['doc'],
	role: CardFieldRole,
	from: number,
	to: number,
	decos: Range<Decoration>[],
): void {
	// Highlight each line slice inside a scalar value (skipping leading indentation).
	const startLineNo = doc.lineAt(from).number;
	const endLineNo = doc.lineAt(to).number;
	for (let lineNo = startLineNo; lineNo <= endLineNo; lineNo++) {
		const line = doc.line(lineNo);
		let segFrom = Math.max(from, line.from);
		const segTo = Math.min(to, line.to);
		if (segFrom === line.from && segFrom < segTo) {
			const leading = line.text.search(/\S/);
			if (leading === -1) continue;
			segFrom = Math.min(segTo, line.from + leading);
		}
		while (segFrom < segTo && doc.sliceString(segFrom, segFrom + 1) === ' ') {
			segFrom++;
		}
		if (segTo <= segFrom) continue;

		decos.push(valueMark(role).range(segFrom, segTo));
		const value = doc.sliceString(segFrom, segTo);
		for (const c of value.matchAll(CLOZE)) {
			const cFrom = segFrom + (c.index ?? 0);
			decos.push(clozeMark(Number(c[1])).range(cFrom, cFrom + c[0].length));
		}
		for (const x of value.matchAll(MATH)) {
			const mFrom = segFrom + (x.index ?? 0);
			decos.push(mathMark.range(mFrom, mFrom + x[0].length));
		}
	}
}

function build(view: EditorView): DecorationSet {
	const doc = view.state.doc;
	const { ranges, hasCards } = view.state.field(cardRangesField);
	if (!hasCards) return Decoration.none;

	const decos: Range<Decoration>[] = [];
	const docLen = doc.length;

	for (const card of ranges) {
		for (let i = card.startLine; i <= card.endLine && i < doc.lines; i++) {
			const line = doc.line(i + 1); // ranges are 0-based, CodeMirror lines 1-based
			decos.push(band[card.index % 2].range(line.from));
			if (i === card.startLine) decos.push(cardStart.range(line.from));
		}

		for (const span of card.spans) {
			const from = Math.max(0, Math.min(span.from, docLen));
			const to = Math.max(from, Math.min(span.to, docLen));
			if (to <= from) continue;

			if (span.kind === 'key') {
				decos.push(keyMark(span.role).range(from, to));
			} else {
				addValueSpanDecorations(doc, span.role, from, to, decos);
			}
		}
	}
	return Decoration.set(decos, true);
}

export const cardYamlHighlight = ViewPlugin.fromClass(
	class {
		decorations: DecorationSet;
		constructor(view: EditorView) {
			this.decorations = build(view);
		}
		update(update: ViewUpdate) {
			if (!update.docChanged) return;
			// The parse result keeps its identity only when no card line changed in text or
			// position, so mapping the decorations gives what a rebuild would.
			const unchanged =
				update.state.field(cardRangesField) ===
				update.startState.field(cardRangesField, false);
			this.decorations = unchanged
				? this.decorations.map(update.changes)
				: build(update.view);
		}
	},
	{
		decorations: (v) => v.decorations,
		// The gutter registers the same field; CodeMirror keeps one instance of it.
		provide: () => cardRangesField,
	},
);
