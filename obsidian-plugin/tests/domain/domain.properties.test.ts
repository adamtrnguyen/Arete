/**
 * Property-based tests for the pure TypeScript domain layer using `fast-check`
 * (automatic shrinking, arbitrary Unicode/strings/numbers, and reproducible seeds).
 */

import fc from 'fast-check';
import { clozeOrdinals, renderCloze } from '@/domain/cloze';
import {
	formatYamlScalar,
	normalizeDepRefs,
	parseAnkiId,
	splitFrontmatter,
} from '@/domain/frontmatter';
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

const cardStatsArb = (cid: number, nid: number): fc.Arbitrary<AnkiCardStats> =>
	fc.record({
		cardId: fc.constant(cid),
		noteId: fc.constant(nid),
		deckName: fc.constantFrom('Default', 'Math', 'Math::Calc', 'Physics::Quantum'),
		due: fc.integer({ min: 0, max: 2_000_000_000 }),
		reps: fc.integer({ min: 0, max: 500 }),
		averageTime: fc.integer({ min: 0, max: 60_000 }),
		lapses: fc.integer({ min: 0, max: 20 }),
		ease: fc.integer({ min: 1300, max: 3000 }),
		difficulty: fc.option(
			fc.oneof(
				fc.double({ min: 0.01, max: 1.0, noNaN: true, noDefaultInfinity: true }),
				fc.constant(Number.NaN),
			),
			{ nil: undefined },
		),
		retrievability: fc.option(
			fc.double({ min: 0.0, max: 1.0, noNaN: true, noDefaultInfinity: true }),
			{ nil: undefined },
		),
		stability: fc.option(
			fc.double({ min: 0.05, max: 500, noNaN: true, noDefaultInfinity: true }),
			{ nil: undefined },
		),
		intervalGrowth: fc.option(
			fc.double({ min: 0.1, max: 5.0, noNaN: true, noDefaultInfinity: true }),
			{ nil: undefined },
		),
		pressFatigue: fc.option(
			fc.double({ min: 0.0, max: 1.0, noNaN: true, noDefaultInfinity: true }),
			{ nil: undefined },
		),
		daysOverdue: fc.option(fc.integer({ min: -30, max: 100 }), { nil: undefined }),
	});

describe('Obsidian domain fast-check property invariants', () => {
	test('splitFrontmatter reconstructs every document losslessly (LF, CRLF, BOM, indented ---)', () => {
		const yamlLineArb = fc.oneof(
			fc.constantFrom(
				'arete: true',
				'deck: Math::Calc',
				'  ---', // indented horizontal rule inside a block scalar must NOT close frontmatter
				'cards:',
				'  - Front: |',
				'      ---',
				'      line two',
				'# comment',
				'',
			),
			fc
				.string({ maxLength: 30 })
				.filter((s) => !s.includes('\n') && !s.includes('\r') && s.trimEnd() !== '---'),
		);
		const bodyLineArb = fc
			.string({ maxLength: 30 })
			.filter((s) => !s.includes('\n') && !s.includes('\r'));

		fc.assert(
			fc.property(
				fc.constantFrom('', '\uFEFF'),
				fc.constantFrom('\n' as const, '\r\n' as const),
				fc.boolean(),
				fc.boolean(),
				fc.constantFrom('', ' ', '  ', '\t'),
				fc.array(yamlLineArb, { maxLength: 6 }),
				fc.array(bodyLineArb, { maxLength: 4 }),
				fc.boolean(),
				(bom, eol, hasOpen, wantClose, openTrail, yamlPart, bodyPart, trailingEol) => {
					if (!hasOpen) {
						const doc = `${bom}not-frontmatter${eol}body`;
						expect(splitFrontmatter(doc)).toBeNull();
						return;
					}
					const hasClose = wantClose;
					const closeLine = '---' + openTrail;
					const doc = hasClose
						? bom +
							['---' + openTrail, ...yamlPart, closeLine, ...bodyPart].join(eol) +
							(trailingEol ? eol : '')
						: bom + ['---' + openTrail, ...yamlPart].join(eol);

					const split = splitFrontmatter(doc);
					expect(split).not.toBeNull();
					if (!split) return;
					expect(split.bom).toBe(bom);

					if (split.status === 'closed') {
						expect(hasClose).toBe(true);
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
				},
			),
			{ numRuns: 200 },
		);
	});

	test('parseAnkiId, formatYamlScalar, and normalizeDepRefs reject invalid shapes safely', () => {
		fc.assert(
			fc.property(
				fc.integer({ min: 0, max: Number.MAX_SAFE_INTEGER }),
				fc.string({ maxLength: 20 }),
				(n, s) => {
					expect(parseAnkiId(n)).toBe(n);
					expect(parseAnkiId(`  ${n}  `)).toBe(n);
					expect(parseAnkiId(-n - 1)).toBeNull();
					expect(parseAnkiId(Number.NaN)).toBeNull();
					expect(parseAnkiId(Number.POSITIVE_INFINITY)).toBeNull();

					expect(formatYamlScalar(null)).toBeNull();
					expect(formatYamlScalar(undefined)).toBeNull();
					expect(formatYamlScalar({ a: n })).toBeNull();
					expect(formatYamlScalar([s])).toBeNull();
					expect(formatYamlScalar(new Date(Number.NaN))).toBeNull();
					expect(formatYamlScalar(s)).toBe(s);

					const refs = normalizeDepRefs([s, n, null, undefined, {}, []]);
					expect(refs.every((r) => typeof r === 'string' && r.length > 0)).toBe(true);
				},
			),
			{ numRuns: 150 },
		);
	});

	test('FSRS retrievability and inverse interval satisfy anchor, inverse, bound, and monotonicity laws', () => {
		fc.assert(
			fc.property(
				fc.double({ min: 0.1, max: 2000, noNaN: true, noDefaultInfinity: true }),
				fc.double({ min: 0, max: 2000, noNaN: true, noDefaultInfinity: true }),
				fc.double({ min: 0, max: 2000, noNaN: true, noDefaultInfinity: true }),
				fc.double({ min: 0, max: 2000, noNaN: true, noDefaultInfinity: true }),
				fc.double({ min: 0.05, max: 1.5, noNaN: true, noDefaultInfinity: true }),
				fc.double({ min: 0.05, max: 0.99, noNaN: true, noDefaultInfinity: true }),
				(s, t1, dt, ds, decay, targetR) => {
					expect(fsrsRetrievability(0, s, decay)).toBe(1);
					expect(fsrsRetrievability(s, s, decay)).toBeCloseTo(0.9, 6);

					const r1 = fsrsRetrievability(t1, s, decay);
					const r2 = fsrsRetrievability(t1 + dt, s, decay);
					const rHigherS = fsrsRetrievability(t1, s + ds, decay);
					expect(r1).toBeGreaterThanOrEqual(0);
					expect(r1).toBeLessThanOrEqual(1);
					expect(r2).toBeLessThanOrEqual(r1 + 1e-12);
					expect(rHigherS).toBeGreaterThanOrEqual(r1 - 1e-12);

					expect(fsrsIntervalForRetention(s, 0.9, decay)).toBeCloseTo(s, 5);
					const ivl = fsrsIntervalForRetention(s, targetR, decay);
					expect(ivl).toBeGreaterThan(0);
					expect(fsrsRetrievability(ivl, s, decay)).toBeCloseTo(targetR, 5);

					expect(Number.isFinite(fsrsRetrievability(10, 30, 1e-9))).toBe(true);
					expect(Number.isFinite(fsrsIntervalForRetention(30, 0.9, 1e-9))).toBe(true);
					expect(fsrsRetrievability(Number.NaN, s, decay)).toBe(0);
				},
			),
			{ numRuns: 200 },
		);
	});

	test('cardState is monotone under worse judged metrics and invariant under modal-only metrics', () => {
		fc.assert(
			fc.property(
				fc.constantFrom('fsrs' as const, 'sm2' as const),
				cardStatsArb(1, 1),
				fc.integer({ min: 0, max: 10 }),
				fc.integer({ min: 0, max: 600 }),
				fc.double({ min: 0, max: 0.5, noNaN: true, noDefaultInfinity: true }),
				fc.double({ min: 0, max: 0.5, noNaN: true, noDefaultInfinity: true }),
				fc.double({ min: 0, max: 25, noNaN: true, noDefaultInfinity: true }),
				(alg, rawBase, addLapses, dropEase, addDiff, dropRet, dropStab) => {
					const base: AnkiCardStats = {
						...rawBase,
						difficulty:
							rawBase.difficulty !== undefined && Number.isFinite(rawBase.difficulty)
								? rawBase.difficulty
								: undefined,
					};
					const settings: CardStateSettings = {
						...DEFAULT_SETTINGS,
						stats_algorithm: alg,
					};

					expect(cardState(base, false, settings).state).toBe('muted');
					const res1 = cardState(base, true, settings);

					const modalPerturbed: AnkiCardStats = {
						...base,
						intervalGrowth: 0.01,
						pressFatigue: 0.99,
						daysOverdue: 999,
					};
					expect(cardState(modalPerturbed, true, settings).state).toBe(res1.state);

					const worse: AnkiCardStats = {
						...base,
						lapses: base.lapses + addLapses,
						ease: Math.max(1300, base.ease - dropEase),
						difficulty:
							base.difficulty !== undefined
								? Math.min(1.0, base.difficulty + addDiff)
								: undefined,
						retrievability:
							base.retrievability !== undefined
								? Math.max(0.0, base.retrievability - dropRet)
								: undefined,
						stability:
							base.stability !== undefined
								? Math.max(0.05, base.stability - dropStab)
								: undefined,
					};
					const res2 = cardState(worse, true, settings);
					expect(STATE_RANK[res2.state]).toBeGreaterThanOrEqual(STATE_RANK[res1.state]);
				},
			),
			{ numRuns: 200 },
		);
	});

	test('shouldReplaceNoteFallback is a strict weak order and statsCache round-trip is idempotent', () => {
		fc.assert(
			fc.property(
				cardStatsArb(101, 10),
				cardStatsArb(102, 10),
				cardStatsArb(103, 10),
				(a, b, c) => {
					for (const alg of ['fsrs', 'sm2'] as const) {
						expect(shouldReplaceNoteFallback(a, a, alg)).toBe(false);
						if (shouldReplaceNoteFallback(a, b, alg)) {
							expect(shouldReplaceNoteFallback(b, a, alg)).toBe(false);
						}
						if (
							shouldReplaceNoteFallback(a, b, alg) &&
							shouldReplaceNoteFallback(b, c, alg)
						) {
							expect(shouldReplaceNoteFallback(a, c, alg)).toBe(true);
						}
					}

					const clean = [a, b, c].map((s) => ({
						...s,
						difficulty:
							s.difficulty !== undefined && Number.isFinite(s.difficulty)
								? s.difficulty
								: undefined,
					}));
					const cache: StatsCache = {
						concepts: {
							'a.md': {
								filePath: 'a.md',
								fileName: 'a.md',
								primaryDeck: 'D',
								totalCards: 3,
								problematicCardsCount: 0,
								problematicCards: [],
								cardStats: Object.fromEntries(clean.map((s) => [s.cardId, s])),
								totalLapses: 0,
								score: 0,
							},
						},
					};
					const ser1 = serializeStatsCache(cache);
					const norm1 = normalizeStatsCache(ser1, 'fsrs');
					const ser2 = serializeStatsCache(norm1);
					expect(ser2).toEqual(ser1);
				},
			),
			{ numRuns: 150 },
		);
	});

	test('clozeOrdinals are unique/sorted and renderCloze never injects HTML tags inside math spans', () => {
		const safeText = fc
			.string({ minLength: 1, maxLength: 12 })
			.filter(
				(s) =>
					!s.includes('}') && !s.includes(':') && !s.includes('$') && !s.includes('\n'),
			);

		fc.assert(
			fc.property(
				fc.integer({ min: 1, max: 6 }),
				fc.integer({ min: 1, max: 6 }),
				safeText,
				safeText,
				fc.option(safeText, { nil: undefined }),
				(n1, n2, ansA, ansB, hint) => {
					const h = hint ? `::${hint}` : '';
					const text = `Plain {{c${n1}::${ansA}${h}}} and $x + {{c${n2}::${ansB}}}$ and $$y={{c${n1}::${ansA}}}$$`;

					const ords = clozeOrdinals(text);
					expect(ords).toEqual([...new Set(ords)].sort((a, b) => a - b));
					expect(ords).toContain(n1);
					expect(ords).toContain(n2);

					for (const side of ['Front', 'Back'] as const) {
						const rendered = renderCloze(text, n1, side);
						const mathSpans = rendered.match(/\$\$[\s\S]+?\$\$|\$[^$\n]+?\$/g) ?? [];
						expect(mathSpans.length).toBe(2);
						for (const span of mathSpans) {
							expect(span).not.toContain('<span');
						}
						expect(rendered).not.toMatch(/\{\{c\d+::/);
					}
				},
			),
			{ numRuns: 150 },
		);
	});

	test('parseSyncReport, pendingPrune, and pruneSummary never throw on arbitrary strings and obey prune gating', () => {
		fc.assert(
			fc.property(fc.string({ maxLength: 80 }), (raw) => {
				const res = parseSyncReport(raw);
				if (res !== null) {
					expect(typeof res.ok).toBe('boolean');
					expect(typeof res.generated).toBe('number');
				}
			}),
			{ numRuns: 150 },
		);

		fc.assert(
			fc.property(
				fc.constantFrom(
					'clean',
					'deleted',
					'unconfirmed',
					'failed',
					'skipped',
					'refused',
					'other',
				),
				fc.integer({ min: 0, max: 20 }),
				fc.integer({ min: 0, max: 10 }),
				fc.boolean(),
				(status, noteCount, deckCount, ok) => {
					const payload = JSON.stringify({
						ok,
						generated: 10,
						changed: 2,
						errors: 0,
						message: null,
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
					expect(pending !== null).toBe(
						status === 'unconfirmed' && noteCount + deckCount > 0,
					);

					const summary = pruneSummary(parsed.prune);
					if (status === 'deleted') {
						expect(summary).toContain('Deleted');
					} else if (status !== 'failed') {
						expect(summary).toMatch(/Nothing/i);
					}
				},
			),
			{ numRuns: 150 },
		);
	});
});
