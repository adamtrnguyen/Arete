/**
 * Deterministic property-based fuzz tests for the pure TypeScript domain layer.
 *
 * Uses a self-contained mulberry32 PRNG (`forAll`) so property testing runs inside
 * `npm run test` with zero extra dependencies and reproducible seeds.
 */

import { clozeOrdinals, renderCloze } from '@/domain/cloze';
import { formatYamlScalar, parseAnkiId, splitFrontmatter } from '@/domain/frontmatter';
import {
	AnkiCardStats,
	CardState,
	CardStateSettings,
	StatsCache,
	cardState,
	fsrsIntervalForRetention,
	fsrsRetrievability,
	normalizeStatsCache,
	serializeStatsCache,
	shouldReplaceNoteFallback,
} from '@/domain/stats';
import { parseSyncReport, pendingPrune, pruneSummary } from '@/domain/syncReport';

class Rng {
	private state: number;

	constructor(seed: number) {
		this.state = seed >>> 0;
	}

	next(): number {
		this.state = (this.state + 0x6d2b79f5) | 0;
		let t = Math.imul(this.state ^ (this.state >>> 15), 1 | this.state);
		t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
		return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
	}

	bool(p = 0.5): boolean {
		return this.next() < p;
	}

	int(min: number, max: number): number {
		return min + Math.floor(this.next() * (max - min + 1));
	}

	float(min: number, max: number): number {
		return min + this.next() * (max - min);
	}

	pick<T>(items: readonly T[]): T {
		return items[this.int(0, items.length - 1)];
	}
}

function forAll(runs: number, seed: number, prop: (rng: Rng, i: number) => void): void {
	const rng = new Rng(seed);
	for (let i = 0; i < runs; i++) {
		prop(rng, i);
	}
}

const STATE_RANK: Record<CardState, number> = {
	muted: 0,
	nodata: 1,
	success: 2,
	warning: 3,
	error: 4,
};

const DEFAULT_SETTINGS: CardStateSettings = {
	stats_algorithm: 'fsrs',
	stats_lapse_threshold: 5,
	stats_difficulty_threshold: 0.85,
	stats_ease_threshold: 2000,
};

describe('Obsidian domain property-based invariants', () => {
	test('splitFrontmatter reconstructs every document losslessly (LF, CRLF, BOM, indented ---)', () => {
		const yamlLines = [
			'arete: true',
			'deck: Math::Calc',
			'  ---', // indented horizontal rule inside a block scalar must NOT close frontmatter
			'cards:',
			'  - Front: |',
			'      ---',
			'      line two',
			'# comment',
			'',
		];
		const bodyLines = ['# Heading', 'Body text', '---', 'After rule', ''];

		forAll(200, 0x1a2b3c4d, (rng) => {
			const bom = rng.bool(0.3) ? '\uFEFF' : '';
			const eol = rng.bool(0.5) ? '\r\n' : '\n';
			const hasOpen = rng.bool(0.85);
			const hasClose = hasOpen && rng.bool(0.8);
			const trailingSpaces = rng.pick(['', ' ', '  ', '\t']);

			if (!hasOpen) {
				const doc = bom + rng.pick(['no frontmatter', '  ---', '---extra']) + eol + 'body';
				expect(splitFrontmatter(doc)).toBeNull();
				return;
			}

			const nYaml = rng.int(0, 6);
			const yamlPart = Array.from({ length: nYaml }, () => rng.pick(yamlLines));
			const nBody = rng.int(0, 4);
			const bodyPart = Array.from({ length: nBody }, () => rng.pick(bodyLines));
			const closeLine = '---' + rng.pick(['', ' ', '\t']);

			const doc = hasClose
				? bom +
					['---' + trailingSpaces, ...yamlPart, closeLine, ...bodyPart].join(eol) +
					(rng.bool(0.5) ? eol : '')
				: bom + ['---' + trailingSpaces, ...yamlPart].join(eol);

			const split = splitFrontmatter(doc);
			expect(split).not.toBeNull();
			if (!split) return;
			expect(split.bom).toBe(bom);
			if (split.status === 'closed') {
				expect(hasClose).toBe(true);
				// Exact byte-for-byte lossless reconstruction.
				const rebuilt =
					split.bom +
					split.openLine +
					split.eol +
					split.raw +
					split.closeLine +
					split.afterClose;
				expect(rebuilt).toBe(doc);
				expect(doc.slice(split.contentStart, split.contentEnd)).toBe(split.raw);
			} else {
				expect(hasClose).toBe(false);
				const hasNewline = doc.length > split.bom.length + split.openLine.length;
				const rebuilt =
					split.bom + split.openLine + (hasNewline ? split.eol : '') + split.raw;
				expect(rebuilt).toBe(doc);
			}
		});
	});

	test('parseAnkiId and formatYamlScalar never return NaN or accept negative/unsafe ids', () => {
		forAll(150, 0x22334455, (rng) => {
			const n = rng.int(0, 1_000_000_000);
			expect(parseAnkiId(n)).toBe(n);
			expect(parseAnkiId(`  ${n}  `)).toBe(n);
			expect(parseAnkiId(-n - 1)).toBeNull();
			expect(parseAnkiId(`-${n + 1}`)).toBeNull();
			expect(parseAnkiId(Number.NaN)).toBeNull();
			expect(parseAnkiId(Number.POSITIVE_INFINITY)).toBeNull();
			expect(parseAnkiId(`${n}.5`)).toBeNull();

			expect(formatYamlScalar(null)).toBeNull();
			expect(formatYamlScalar(undefined)).toBeNull();
			expect(formatYamlScalar({})).toBeNull();
			expect(formatYamlScalar([n])).toBeNull();
			expect(formatYamlScalar(new Date(Number.NaN))).toBeNull();
			expect(formatYamlScalar(n)).toBe(String(n));
		});
	});

	test('FSRS retrievability and inverse interval satisfy anchor, inverse, bound, and monotonicity laws', () => {
		forAll(200, 0x33445566, (rng) => {
			const s = rng.float(0.1, 2000);
			const t1 = rng.float(0, 1500);
			const dt = rng.float(0, 1500);
			const ds = rng.float(0, 1500);
			const decay = rng.float(0.05, 1.5);
			const targetR = rng.float(0.05, 0.99);

			expect(fsrsRetrievability(0, s, decay)).toBe(1);
			expect(fsrsRetrievability(s, s, decay)).toBeCloseTo(0.9, 6);

			const r1 = fsrsRetrievability(t1, s, decay);
			const r2 = fsrsRetrievability(t1 + dt, s, decay);
			const rHigherS = fsrsRetrievability(t1, s + ds, decay);
			expect(r1).toBeGreaterThanOrEqual(0);
			expect(r1).toBeLessThanOrEqual(1);
			expect(r2).toBeLessThanOrEqual(r1 + 1e-12);
			expect(rHigherS).toBeGreaterThanOrEqual(r1 - 1e-12);

			const ivl90 = fsrsIntervalForRetention(s, 0.9, decay);
			expect(ivl90).toBeCloseTo(s, 5);

			const ivl = fsrsIntervalForRetention(s, targetR, decay);
			expect(ivl).toBeGreaterThan(0);
			expect(fsrsRetrievability(ivl, s, decay)).toBeCloseTo(targetR, 5);

			// Non-finite / extreme decay never yields NaN or Infinity.
			expect(Number.isFinite(fsrsRetrievability(10, 30, 1e-9))).toBe(true);
			expect(Number.isFinite(fsrsIntervalForRetention(30, 0.9, 1e-9))).toBe(true);
			expect(fsrsRetrievability(Number.NaN, s, decay)).toBe(0);
		});
	});

	test('cardState is monotone under worse judged metrics and invariant under modal-only metrics', () => {
		forAll(200, 0x44556677, (rng) => {
			const alg = rng.pick(['fsrs', 'sm2'] as const);
			const settings: CardStateSettings = { ...DEFAULT_SETTINGS, stats_algorithm: alg };
			const base: AnkiCardStats = {
				cardId: 1,
				noteId: 1,
				deckName: 'D',
				due: 0,
				reps: 10,
				averageTime: 5000,
				lapses: rng.int(0, 8),
				ease: rng.int(1300, 2600),
				difficulty: rng.bool(0.8) ? rng.float(0.1, 1.0) : undefined,
				retrievability: rng.bool(0.8) ? rng.float(0.4, 1.0) : undefined,
				stability: rng.bool(0.8) ? rng.float(0.5, 100) : undefined,
				intervalGrowth: rng.float(0.2, 3.0),
				pressFatigue: rng.float(0.0, 1.0),
				daysOverdue: rng.int(-5, 30),
			};

			// Unsynced cards are always muted regardless of metrics.
			expect(cardState(base, false, settings).state).toBe('muted');

			const res1 = cardState(base, true, settings);

			// Modal-only metrics must NEVER alter cardState.state.
			const modalPerturbed: AnkiCardStats = {
				...base,
				intervalGrowth: 0.01,
				pressFatigue: 0.99,
				daysOverdue: 999,
			};
			expect(cardState(modalPerturbed, true, settings).state).toBe(res1.state);

			// Worsening every judged metric must never improve the card state rank.
			const worse: AnkiCardStats = {
				...base,
				lapses: base.lapses + rng.int(0, 5),
				ease: Math.max(1300, base.ease - rng.int(0, 500)),
				difficulty:
					base.difficulty !== undefined
						? Math.min(1.0, base.difficulty + rng.float(0, 0.4))
						: undefined,
				retrievability:
					base.retrievability !== undefined
						? Math.max(0.0, base.retrievability - rng.float(0, 0.4))
						: undefined,
				stability:
					base.stability !== undefined
						? Math.max(0.1, base.stability - rng.float(0, 20))
						: undefined,
			};
			const res2 = cardState(worse, true, settings);
			expect(STATE_RANK[res2.state]).toBeGreaterThanOrEqual(STATE_RANK[res1.state]);
		});
	});

	test('shouldReplaceNoteFallback is a strict weak order and statsCache round-trip is idempotent', () => {
		const mkCard = (rng: Rng, cid: number, nid: number): AnkiCardStats => ({
			cardId: cid,
			noteId: nid,
			deckName: 'D',
			due: 0,
			reps: 5,
			averageTime: 1000,
			lapses: rng.int(0, 6),
			ease: rng.pick([1500, 2000, 2500]),
			difficulty: rng.pick([undefined, 0.3, 0.7, 0.9, Number.NaN]),
		});

		forAll(150, 0x55667788, (rng) => {
			for (const alg of ['fsrs', 'sm2'] as const) {
				const a = mkCard(rng, 1, 10);
				const b = mkCard(rng, 2, 10);
				const c = mkCard(rng, 3, 10);

				// Irreflexivity
				expect(shouldReplaceNoteFallback(a, a, alg)).toBe(false);
				// Asymmetry
				if (shouldReplaceNoteFallback(a, b, alg)) {
					expect(shouldReplaceNoteFallback(b, a, alg)).toBe(false);
				}
				// Transitivity
				if (shouldReplaceNoteFallback(a, b, alg) && shouldReplaceNoteFallback(b, c, alg)) {
					expect(shouldReplaceNoteFallback(a, c, alg)).toBe(true);
				}
			}

			// Serialize -> normalize -> serialize is strictly idempotent.
			const cards = [mkCard(rng, 101, 10), mkCard(rng, 102, 10), mkCard(rng, 103, 20)].map(
				(s) => ({
					...s,
					difficulty:
						s.difficulty !== undefined && Number.isFinite(s.difficulty)
							? s.difficulty
							: undefined,
				}),
			);
			const cache: StatsCache = {
				concepts: {
					'a.md': {
						filePath: 'a.md',
						fileName: 'a.md',
						primaryDeck: 'D',
						totalCards: 3,
						problematicCardsCount: 0,
						problematicCards: [],
						cardStats: Object.fromEntries(cards.map((s) => [s.cardId, s])),
						totalLapses: 0,
						score: 0,
					},
				},
			};
			const ser1 = serializeStatsCache(cache);
			const norm1 = normalizeStatsCache(ser1, 'fsrs');
			const ser2 = serializeStatsCache(norm1);
			expect(ser2).toEqual(ser1);
		});
	});

	test('clozeOrdinals are unique/sorted and renderCloze never injects HTML tags inside math spans', () => {
		forAll(150, 0x66778899, (rng) => {
			const n1 = rng.int(1, 5);
			const n2 = rng.int(1, 5);
			const hint = rng.bool(0.5) ? `::hint${n1}` : '';
			const text = `Plain {{c${n1}::ansA${hint}}} and $x + {{c${n2}::ansB}}$ and $$y={{c${n1}::ansC}}$$`;

			const ords = clozeOrdinals(text);
			expect(ords).toEqual([...new Set(ords)].sort((a, b) => a - b));
			expect(ords).toContain(n1);
			expect(ords).toContain(n2);

			for (const side of ['Front', 'Back'] as const) {
				const rendered = renderCloze(text, n1, side);
				// Every math span in the rendered output must remain free of `<span`.
				const mathSpans = rendered.match(/\$\$[\s\S]+?\$\$|\$[^$\n]+?\$/g) ?? [];
				expect(mathSpans.length).toBe(2);
				for (const span of mathSpans) {
					expect(span).not.toContain('<span');
				}
				// No raw `{{c...}}` markers survive rendering.
				expect(rendered).not.toMatch(/\{\{c\d+::/);
			}
		});
	});

	test('parseSyncReport, pendingPrune, and pruneSummary obey confirmation and safety contracts', () => {
		const statuses = [
			'clean',
			'deleted',
			'unconfirmed',
			'failed',
			'skipped',
			'refused',
			'other',
		];

		forAll(150, 0x778899aa, (rng) => {
			// Arbitrary garbage never throws.
			const garbage = rng.pick(['', 'not json', 'null', '[]', '{"ok":"yes"}', '{bad']);
			expect(parseSyncReport(garbage)).toBeNull();

			const status = rng.pick(statuses);
			const noteCount = rng.int(0, 10);
			const deckCount = rng.int(0, 5);
			const payload = JSON.stringify({
				ok: rng.bool(),
				generated: rng.int(0, 20),
				changed: rng.int(0, 20),
				errors: rng.int(0, 5),
				message: rng.bool() ? 'msg' : null,
				prune: {
					plan_digest: 'a'.repeat(64),
					status,
					message: 'detail',
					notes: [],
					decks: [],
					note_count: noteCount,
					deck_count: deckCount,
				},
			});
			const parsed = parseSyncReport(payload);
			expect(parsed).not.toBeNull();
			if (!parsed || !parsed.prune) return;

			const pending = pendingPrune(parsed);
			const shouldWait = status === 'unconfirmed' && noteCount + deckCount > 0;
			expect(pending !== null).toBe(shouldWait);

			const summary = pruneSummary(parsed.prune);
			if (status === 'deleted') {
				expect(summary).toContain('Deleted');
			} else if (status !== 'failed') {
				expect(summary).toMatch(/Nothing/i);
			}
		});
	});
});
