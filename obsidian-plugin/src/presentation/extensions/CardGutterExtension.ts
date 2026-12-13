import { EditorView, gutter, GutterMarker, Decoration, DecorationSet } from '@codemirror/view';
import {
	RangeSet,
	RangeSetBuilder,
	StateField,
	StateEffect,
	Text,
	Transaction,
} from '@codemirror/state';
import { setIcon, setTooltip } from 'obsidian';
import type {
	AnkiCardStats,
	CardState,
	CardStateResult,
	CardStateSettings,
	MetricState,
} from '@/domain/stats';
import { cardState, formatGutterStats } from '@/domain/stats';
import { debugLog } from '@/domain/debugLog';
import { DEFAULT_SETTINGS } from '@/domain/settings';
import { cardStateClass, flagClass } from '@/presentation/cardStateClass';
import {
	CardParserService,
	isOpeningFrontmatterLine,
	ParseResult,
} from '@/application/services/CardParserService';

// Re-use interfaces from service
// Effect to trigger card highlight
export const highlightCardEffect = StateEffect.define<{ cardIndex: number } | null>();

// Line decoration for highlighting
const highlightDecoration = Decoration.line({ class: 'arete-card-highlight' });

// Skip to bottom button marker
class SkipToBottomMarker extends GutterMarker {
	targetLine: number;
	view: EditorView;

	constructor(targetLine: number, view: EditorView) {
		super();
		this.targetLine = targetLine;
		this.view = view;
	}

	// CodeMirror keeps the existing DOM when this returns true.
	eq(other: GutterMarker): boolean {
		return (
			other instanceof SkipToBottomMarker &&
			other.targetLine === this.targetLine &&
			other.view === this.view
		);
	}

	toDOM() {
		const doc = this.view.dom?.ownerDocument ?? activeDocument;
		const marker = doc.createElement('div');
		marker.className = 'arete-skip-button';
		setIcon(marker, 'arrow-down');
		setTooltip(marker, 'Skip to end of frontmatter');

		marker.addEventListener('click', (e) => {
			e.preventDefault();
			e.stopPropagation();
			// Clear any card highlight
			this.view.dispatch({
				effects: highlightCardEffect.of(null),
			});
			// Scroll so the frontmatter end line is at the top
			const line = this.view.state.doc.line(this.targetLine + 1);
			this.view.dispatch({
				effects: EditorView.scrollIntoView(line.from, { y: 'start' }),
			});
		});

		return marker;
	}
}

/** A difficulty or lapse figure. `ok` shows green only for difficulty. */
function statSpan(
	doc: Document,
	text: string,
	state: MetricState,
	okIsSuccess: boolean,
): HTMLElement {
	const span = doc.createElement('span');
	span.className = 'arete-gutter-stat';
	span.textContent = text;
	const flag = flagClass(state);
	if (flag) span.classList.add(flag);
	else if (state === 'ok' && okIsSuccess) span.classList.add('mod-success');
	return span;
}

// Custom gutter marker for cards
class CardGutterMarker extends GutterMarker {
	index: number;
	isStart: boolean;
	isEnd: boolean;
	stats: AnkiCardStats | null;
	algorithm: 'fsrs' | 'sm2';
	isSynced: boolean;
	state: CardState;
	diffState: MetricState;
	lapseState: MetricState;
	onClick: () => void;

	constructor(
		index: number,
		isStart: boolean,
		isEnd: boolean,
		stats: AnkiCardStats | null,
		algorithm: 'fsrs' | 'sm2',
		isSynced: boolean,
		result: CardStateResult,
		onClick: () => void,
	) {
		super();
		this.index = index;
		this.isStart = isStart;
		this.isEnd = isEnd;
		this.stats = stats;
		this.algorithm = algorithm;
		this.isSynced = isSynced;
		this.state = result.state;
		this.diffState = algorithm === 'fsrs' ? result.metrics.difficulty : result.metrics.ease;
		this.lapseState = result.metrics.lapses;
		this.onClick = onClick;
	}

	// CodeMirror keeps the existing DOM (and its listeners) when this returns true, so
	// every data field is compared. `stats` is compared by reference: the stats cache
	// replaces a card's object on refresh and never mutates it. `onClick` is left out
	// because it only forwards `index` to the gutter's click callback.
	eq(other: GutterMarker): boolean {
		return (
			other instanceof CardGutterMarker &&
			other.index === this.index &&
			other.isStart === this.isStart &&
			other.isEnd === this.isEnd &&
			other.stats === this.stats &&
			other.algorithm === this.algorithm &&
			other.isSynced === this.isSynced &&
			other.state === this.state &&
			other.diffState === this.diffState &&
			other.lapseState === this.lapseState
		);
	}

	toDOM(view: EditorView) {
		const doc = view.dom?.ownerDocument ?? activeDocument;
		const marker = doc.createElement('div');
		marker.className = 'arete-gutter-marker';
		marker.dataset.cardIndex = String(this.index);

		if (this.isStart) marker.classList.add('is-start');
		if (this.isEnd) marker.classList.add('is-end');
		if (this.isSynced) marker.classList.add('is-synced');
		const stateClass = cardStateClass(this.state);
		if (stateClass) marker.classList.add(stateClass);

		// Text and tooltip come from the domain formatter; colour comes from the card state.
		const visuals = formatGutterStats(this.stats, this.algorithm, this.isSynced);
		if (visuals.tooltip) setTooltip(marker, visuals.tooltip);

		if (this.isStart) {
			const infoContainer = doc.createElement('div');
			infoContainer.className = 'arete-gutter-info-container';

			// Index Badge
			const badge = doc.createElement('span');
			badge.className = 'arete-gutter-badge';
			badge.textContent = String(this.index + 1);
			infoContainer.appendChild(badge);

			// Stats (Difficulty / Lapses)
			if (visuals.diffText) {
				infoContainer.appendChild(statSpan(doc, visuals.diffText, this.diffState, true));
			}

			if (visuals.lapseText) {
				infoContainer.appendChild(statSpan(doc, visuals.lapseText, this.lapseState, false));
			}

			marker.appendChild(infoContainer);
		}

		// The bar draws in the marker's state colour (see gutter.css).
		const bar = doc.createElement('div');
		bar.className = 'arete-gutter-bar';
		marker.appendChild(bar);

		// Update every line of this card in this editor without touching other panes.
		// Hover and active are separate classes so moving the pointer never clears selection.
		const setCardHover = (hover: boolean) => {
			view.dom
				.querySelectorAll<HTMLElement>(
					`.arete-gutter-marker[data-card-index="${this.index}"]`,
				)
				.forEach((el) => {
					el.toggleClass('is-hovered', hover);
				});
		};

		const setCardActive = () => {
			view.dom
				.querySelectorAll<HTMLElement>('.arete-gutter-marker.is-active')
				.forEach((el) => el.toggleClass('is-active', false));
			view.dom
				.querySelectorAll<HTMLElement>(
					`.arete-gutter-marker[data-card-index="${this.index}"]`,
				)
				.forEach((el) => el.toggleClass('is-active', true));
		};

		marker.addEventListener('mouseenter', () => setCardHover(true));
		marker.addEventListener('mouseleave', () => setCardHover(false));

		marker.addEventListener('click', (e) => {
			e.preventDefault();
			e.stopPropagation();

			debugLog(
				'[Arete] Gutter click:',
				this.stats
					? `card ${this.index + 1}, NID ${this.stats.noteId}, difficulty ${this.stats.difficulty}`
					: `card ${this.index + 1}, no stats`,
			);

			setCardActive();
			setCardHover(true);
			this.onClick();
		});

		return marker;
	}
}

function parseDoc(doc: Text): ParseResult {
	const scan = CardParserService.scanFrontmatterLines(doc.iterLines());
	if ('fastResult' in scan) return scan.fastResult;
	const endOffset = scan.closeLine !== null ? doc.line(scan.closeLine + 1).to : doc.length;
	return CardParserService.parseCards(doc.sliceString(0, endOffset));
}

/**
 * True when every change in `tr` starts after the region that determines `result`:
 * - For closed frontmatter: after the closing `---` line.
 * - For a plain note with no opening `---` on line 1: after line 1 (only an edit
 *   touching line 1 can introduce frontmatter).
 */
function editsAfterFrontmatter(result: ParseResult, tr: Transaction): boolean {
	let boundaryEnd: number;
	if (result.frontmatterEndLine !== null) {
		boundaryEnd = tr.startState.doc.line(result.frontmatterEndLine + 1).to;
	} else {
		const firstLine = tr.startState.doc.line(1);
		if (isOpeningFrontmatterLine(firstLine.text)) return false;
		boundaryEnd = firstLine.to;
	}
	let after = true;
	tr.changes.iterChangedRanges((fromA) => {
		if (fromA <= boundaryEnd) after = false;
	});
	return after;
}

/**
 * The `CardParserService.parseCards` result for the current document, shared by the
 * card gutter and the card YAML highlight. The value keeps its identity across a
 * transaction only when every line it describes is unchanged in text and position,
 * so readers may reuse what they built from it.
 */
export const cardRangesField = StateField.define<ParseResult>({
	create(state) {
		return parseDoc(state.doc);
	},
	update(result, tr) {
		if (!tr.docChanged || editsAfterFrontmatter(result, tr)) return result;
		const next = parseDoc(tr.state.doc);
		if (
			!result.hasCards &&
			!next.hasCards &&
			result.ranges.length === 0 &&
			next.ranges.length === 0 &&
			result.frontmatterEndLine === next.frontmatterEndLine
		) {
			return result;
		}
		return next;
	},
});

// State field to track highlighted card decorations
const cardHighlightField = StateField.define<DecorationSet>({
	create() {
		return Decoration.none;
	},
	update(decorations, tr) {
		if (tr.docChanged) {
			decorations = decorations.map(tr.changes);
		}
		// Check for highlight effect
		for (const e of tr.effects) {
			if (e.is(highlightCardEffect)) {
				if (e.value === null) {
					// Clear highlight
					return Decoration.none;
				}

				const cardIndex = e.value.cardIndex;
				const result = tr.state.field(cardRangesField);
				const range = result.ranges.find((r) => r.index === cardIndex);

				if (range) {
					const builder = new RangeSetBuilder<Decoration>();
					for (let lineNum = range.startLine; lineNum <= range.endLine; lineNum++) {
						if (lineNum >= tr.state.doc.lines) break;
						const line = tr.state.doc.line(lineNum + 1);
						builder.add(line.from, line.from, highlightDecoration);
					}
					return builder.finish();
				}
				return Decoration.none;
			}
		}
		return decorations;
	},
	provide: (f) => EditorView.decorations.from(f),
});

// Create the gutter extension
export function createCardGutter(
	onCardClick: (cardIndex: number, view: EditorView) => void,
	getCardStats: (
		nid: number | null,
		cid: number | null,
		view: EditorView,
	) => AnkiCardStats | null = () => null,
	// Algorithm and cut-offs are read on every call so settings changes take effect live.
	getSettings: () => CardStateSettings = () => DEFAULT_SETTINGS,
) {
	// CodeMirror calls `markers` on every view update (cursor move, scroll, focus,
	// keystroke). The marker set is rebuilt only when the parse result, a card's stats
	// object, or card-health settings changed; otherwise the previous set is returned.
	const cache = new WeakMap<
		EditorView,
		{
			result: ParseResult;
			stats: (AnkiCardStats | null)[];
			thresholds: CardStateSettings;
			markers: RangeSet<GutterMarker>;
		}
	>();

	return [
		cardRangesField,
		cardHighlightField,
		gutter({
			class: 'arete-card-gutter',
			markers: (view) => {
				const result = view.state.field(cardRangesField);
				// Stats are looked up once per card, and on every call, so a stats refresh
				// shows at the next view update as it would without the cache.
				const cardStats = result.ranges.map((range) =>
					range.nid || range.cid ? getCardStats(range.nid, range.cid, view) : null,
				);
				const t = getSettings();
				const cached = cache.get(view);
				if (
					cached &&
					cached.result === result &&
					cached.stats.length === cardStats.length &&
					cached.stats.every((s, i) => s === cardStats[i]) &&
					cached.thresholds.stats_algorithm === t.stats_algorithm &&
					cached.thresholds.stats_lapse_threshold === t.stats_lapse_threshold &&
					cached.thresholds.stats_difficulty_threshold === t.stats_difficulty_threshold &&
					cached.thresholds.stats_ease_threshold === t.stats_ease_threshold
				) {
					return cached.markers;
				}
				const thresholds: CardStateSettings = {
					stats_algorithm: t.stats_algorithm,
					stats_lapse_threshold: t.stats_lapse_threshold,
					stats_difficulty_threshold: t.stats_difficulty_threshold,
					stats_ease_threshold: t.stats_ease_threshold,
				};

				const builder = new RangeSetBuilder<GutterMarker>();

				if (result.hasCards && result.frontmatterEndLine !== null) {
					const firstLine = view.state.doc.line(1);
					builder.add(
						firstLine.from,
						firstLine.from,
						new SkipToBottomMarker(result.frontmatterEndLine, view),
					);
				}

				result.ranges.forEach((range, rangeIndex) => {
					const stats = cardStats[rangeIndex];
					const isSynced = !!range.nid;
					const state = cardState(stats, isSynced, thresholds);
					for (let lineNum = range.startLine; lineNum <= range.endLine; lineNum++) {
						if (lineNum >= view.state.doc.lines) break;

						const line = view.state.doc.line(lineNum + 1); // 1-indexed
						const isStart = lineNum === range.startLine;
						const isEnd = lineNum === range.endLine;

						builder.add(
							line.from,
							line.from,
							new CardGutterMarker(
								range.index,
								isStart,
								isEnd,
								stats,
								thresholds.stats_algorithm,
								isSynced,
								state,
								() => onCardClick(range.index, view),
							),
						);
					}
				});

				const markers = builder.finish();
				cache.set(view, { result, stats: cardStats, thresholds, markers });
				return markers;
			},
		}),
	];
}
