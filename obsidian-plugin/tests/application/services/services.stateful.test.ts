/**
 * Stateful model-based and property-based `fast-check` tests for Obsidian application services:
 * - `SyncScheduler`: async mutual exclusion, save coalescing, error recovery, disposal
 * - `FrontmatterService`: stateful AST edits preserving BOM, CRLF/LF, comments, and body
 * - `StatsService`: deck-tree aggregation conservation laws and threshold recomputation
 */

import fc from 'fast-check';
import { App } from 'obsidian';
import { isMap, parse as parseYaml } from 'yaml';
import { editFrontmatterText, syncYamlMap } from '@/application/services/FrontmatterService';
import { StatsService } from '@/application/services/StatsService';
import {
	SyncRequest,
	SyncScheduler,
	SyncSchedulerHost,
} from '@/application/services/SyncScheduler';
import { splitFrontmatter } from '@/domain/frontmatter';
import { CardStatsSource } from '@/domain/ports';
import { DEFAULT_SETTINGS, AretePluginSettings } from '@/domain/settings';
import { AnkiCardStats, ConceptStats, StatsNode, uniqueCardStats } from '@/domain/stats';

// ---------------------------------------------------------------------------
// 1. SyncScheduler async stateful model test
// ---------------------------------------------------------------------------

interface DeferredRun {
	request: SyncRequest;
	resolve: () => void;
	reject: (err: Error) => void;
}

interface SchedulerModel {
	closed: boolean;
	running: boolean;
	queuedFiles: Set<string>;
	currentTarget: string | null | undefined;
	busyCount: number;
	startedTargets: Array<string | null>;
}

class SchedulerReal {
	readonly scheduler: SyncScheduler;
	inFlight = 0;
	maxConcurrent = 0;
	busyCount = 0;
	queueEvents = 0;
	pendingRun: DeferredRun | null = null;
	startedTargets: Array<string | null> = [];
	pendingPromises: Promise<unknown>[] = [];

	constructor() {
		const host: SyncSchedulerHost = {
			run: (request) => {
				this.inFlight++;
				this.maxConcurrent = Math.max(this.maxConcurrent, this.inFlight);
				this.startedTargets.push(request.targetPath);
				return new Promise<void>((resolve, reject) => {
					this.pendingRun = {
						request,
						resolve: () => {
							this.inFlight--;
							this.pendingRun = null;
							resolve();
						},
						reject: (err) => {
							this.inFlight--;
							this.pendingRun = null;
							reject(err);
						},
					};
				});
			},
			busy: () => {
				this.busyCount++;
			},
			queueChanged: () => {
				this.queueEvents++;
			},
		};
		this.scheduler = new SyncScheduler(host);
	}
}

async function flushMicrotasks(): Promise<void> {
	for (let i = 0; i < 6; i++) {
		await Promise.resolve();
	}
}

class RequestManualCmd implements fc.AsyncCommand<SchedulerModel, SchedulerReal> {
	constructor(
		private readonly prune: boolean,
		private readonly targetPath: string | null,
		private readonly force: boolean,
	) {}

	check(): boolean {
		return true;
	}

	async run(m: SchedulerModel, r: SchedulerReal): Promise<void> {
		const p = r.scheduler.requestManual({
			prune: this.prune,
			targetPath: this.targetPath,
			force: this.force,
		});
		r.pendingPromises.push(p);
		await flushMicrotasks();

		if (m.closed) {
			expect(await p).toBe(false);
		} else if (m.running) {
			m.busyCount++;
			expect(await p).toBe(false);
		} else {
			m.running = true;
			m.currentTarget = this.targetPath;
			m.startedTargets.push(this.targetPath);
		}

		expect(r.maxConcurrent).toBeLessThanOrEqual(1);
		expect(r.scheduler.isRunning).toBe(m.running);
		expect(r.scheduler.isQueued).toBe(m.queuedFiles.size > 0);
		expect(r.busyCount).toBe(m.busyCount);
		expect(r.startedTargets).toEqual(m.startedTargets);
	}

	toString(): string {
		return `RequestManual(${this.targetPath})`;
	}
}

class RequestSaveCmd implements fc.AsyncCommand<SchedulerModel, SchedulerReal> {
	constructor(private readonly filePath: string) {}

	check(): boolean {
		return true;
	}

	async run(m: SchedulerModel, r: SchedulerReal): Promise<void> {
		const p = r.scheduler.requestSave(this.filePath);
		r.pendingPromises.push(p);
		await flushMicrotasks();

		if (!m.closed) {
			if (m.running) {
				m.queuedFiles.add(this.filePath);
			} else {
				m.running = true;
				m.currentTarget = this.filePath;
				m.startedTargets.push(this.filePath);
			}
		}

		expect(r.maxConcurrent).toBeLessThanOrEqual(1);
		expect(r.scheduler.isRunning).toBe(m.running);
		expect(r.scheduler.isQueued).toBe(m.queuedFiles.size > 0);
		expect(r.startedTargets).toEqual(m.startedTargets);
	}

	toString(): string {
		return `RequestSave(${this.filePath})`;
	}
}

class FinishRunCmd implements fc.AsyncCommand<SchedulerModel, SchedulerReal> {
	constructor(private readonly fail: boolean) {}

	check(m: Readonly<SchedulerModel>): boolean {
		return m.running;
	}

	async run(m: SchedulerModel, r: SchedulerReal): Promise<void> {
		const active = r.pendingRun;
		expect(active).not.toBeNull();
		if (!active) return;

		if (this.fail) {
			active.reject(new Error('simulated sync failure'));
		} else {
			active.resolve();
		}
		await flushMicrotasks();

		if (!m.closed && m.queuedFiles.size > 0) {
			const files = [...m.queuedFiles];
			m.queuedFiles.clear();
			const followUpTarget = files.length === 1 ? files[0] : null;
			m.running = true;
			m.currentTarget = followUpTarget;
			m.startedTargets.push(followUpTarget);
		} else {
			m.running = false;
			m.currentTarget = undefined;
		}

		expect(r.maxConcurrent).toBeLessThanOrEqual(1);
		expect(r.scheduler.isRunning).toBe(m.running);
		expect(r.scheduler.isQueued).toBe(m.queuedFiles.size > 0);
		expect(r.startedTargets).toEqual(m.startedTargets);
	}

	toString(): string {
		return `FinishRun(fail=${this.fail})`;
	}
}

class DisposeCmd implements fc.AsyncCommand<SchedulerModel, SchedulerReal> {
	check(m: Readonly<SchedulerModel>): boolean {
		return !m.closed;
	}

	async run(m: SchedulerModel, r: SchedulerReal): Promise<void> {
		r.scheduler.dispose();
		m.closed = true;
		m.queuedFiles.clear();
		expect(r.scheduler.isQueued).toBe(false);
	}

	toString(): string {
		return 'Dispose()';
	}
}

// ---------------------------------------------------------------------------
// 2. FrontmatterService stateful AST edit machine
// ---------------------------------------------------------------------------

interface FmModel {
	bom: string;
	eol: '\n' | '\r\n';
	bodyRaw: string;
	data: Record<string, unknown>;
}

interface FmReal {
	text: string;
}

class SetKeyCmd implements fc.Command<FmModel, FmReal> {
	constructor(
		private readonly key: string,
		private readonly value: string,
	) {}

	check(): boolean {
		return true;
	}

	run(m: FmModel, r: FmReal): void {
		m.data[this.key] = this.value;
		r.text = editFrontmatterText(r.text, (doc) => {
			if (isMap(doc.contents)) {
				syncYamlMap(doc, doc.contents, m.data);
			}
		});
		assertFrontmatterMatchesModel(m, r.text);
	}

	toString(): string {
		return `SetKey(${this.key}=${JSON.stringify(this.value)})`;
	}
}

class DeleteOptionalKeyCmd implements fc.Command<FmModel, FmReal> {
	constructor(private readonly key: string) {}

	check(m: Readonly<FmModel>): boolean {
		return this.key in m.data;
	}

	run(m: FmModel, r: FmReal): void {
		delete m.data[this.key];
		r.text = editFrontmatterText(r.text, (doc) => {
			if (isMap(doc.contents)) {
				syncYamlMap(doc, doc.contents, m.data);
			}
		});
		assertFrontmatterMatchesModel(m, r.text);
	}

	toString(): string {
		return `DeleteKey(${this.key})`;
	}
}

class UpdateNestedAnkiCmd implements fc.Command<FmModel, FmReal> {
	constructor(
		private readonly nid: string,
		private readonly cid: string,
	) {}

	check(): boolean {
		return true;
	}

	run(m: FmModel, r: FmReal): void {
		m.data.anki = { nid: this.nid, cid: this.cid };
		r.text = editFrontmatterText(r.text, (doc) => {
			if (isMap(doc.contents)) {
				syncYamlMap(doc, doc.contents, m.data);
			}
		});
		assertFrontmatterMatchesModel(m, r.text);
	}

	toString(): string {
		return `UpdateAnki(${this.nid}, ${this.cid})`;
	}
}

class AbortEditCmd implements fc.Command<FmModel, FmReal> {
	check(): boolean {
		return true;
	}

	run(_m: FmModel, r: FmReal): void {
		const before = r.text;
		const after = editFrontmatterText(r.text, () => false);
		expect(after).toBe(before);
	}

	toString(): string {
		return 'AbortEdit()';
	}
}

function assertFrontmatterMatchesModel(m: FmModel, text: string): void {
	expect(text.startsWith(m.bom)).toBe(true);
	if (m.eol === '\r\n') {
		expect(text.replace(/\r\n/g, '')).not.toContain('\n');
	} else {
		expect(text).not.toContain('\r');
	}
	const split = splitFrontmatter(text);
	expect(split?.status).toBe('closed');
	if (!split || split.status !== 'closed') return;
	expect(split.afterClose).toBe(m.bodyRaw);
	expect(split.raw).toContain('# keep-top');
	const parsed = parseYaml(split.raw) as Record<string, unknown>;
	expect(parsed).toEqual(m.data);
}

// ---------------------------------------------------------------------------
// 3. StatsService tree-aggregation conservation helper
// ---------------------------------------------------------------------------

function checkTreeConservation(node: StatsNode): {
	count: number;
	lapses: number;
	problematic: number;
	stateSum: number;
} {
	const stateSum =
		node.stateCounts.success +
		node.stateCounts.warning +
		node.stateCounts.error +
		node.stateCounts.nodata;

	if (node.count > 0) {
		expect(node.score).toBeCloseTo(node.problematicCount / node.count, 10);
		expect(node.score).toBeGreaterThanOrEqual(0);
		expect(node.score).toBeLessThanOrEqual(1);
	} else {
		expect(node.score).toBe(0);
	}

	if (node.isLeaf) {
		return {
			count: node.count,
			lapses: node.lapses,
			problematic: node.problematicCount,
			stateSum,
		};
	}

	let sumCount = 0;
	let sumLapses = 0;
	let sumProb = 0;
	let sumStates = 0;
	for (let i = 0; i < node.children.length; i++) {
		if (i > 0) {
			expect(node.children[i - 1].score).toBeGreaterThanOrEqual(node.children[i].score);
		}
		const c = checkTreeConservation(node.children[i]);
		sumCount += c.count;
		sumLapses += c.lapses;
		sumProb += c.problematic;
		sumStates += c.stateSum;
	}

	expect(node.count).toBe(sumCount);
	expect(node.lapses).toBe(sumLapses);
	expect(node.problematicCount).toBe(sumProb);
	expect(stateSum).toBe(sumStates);
	return { count: sumCount, lapses: sumLapses, problematic: sumProb, stateSum };
}

// ---------------------------------------------------------------------------
// Test suites
// ---------------------------------------------------------------------------

describe('Obsidian application services fast-check stateful & property tests', () => {
	test('SyncScheduler obeys mutual exclusion, coalescing, error recovery, and disposal across command sequences', async () => {
		const errorSpy = jest.spyOn(console, 'error').mockImplementation(() => {});
		try {
			const fileArb = fc.constantFrom('a.md', 'b.md', 'sub/c.md');
			const commandsArb = fc.commands(
				[
					fc
						.tuple(fc.boolean(), fc.option(fileArb, { nil: null }), fc.boolean())
						.map(([p, t, f]) => new RequestManualCmd(p, t, f)),
					fileArb.map((f) => new RequestSaveCmd(f)),
					fc.boolean().map((fail) => new FinishRunCmd(fail)),
					fc.constant(new DisposeCmd()),
				],
				{ maxCommands: 20 },
			);

			await fc.assert(
				fc.asyncProperty(commandsArb, async (cmds) => {
					const setup = () => ({
						model: {
							closed: false,
							running: false,
							queuedFiles: new Set<string>(),
							currentTarget: undefined,
							busyCount: 0,
							startedTargets: [],
						} as SchedulerModel,
						real: new SchedulerReal(),
					});
					await fc.asyncModelRun(setup, cmds);
				}),
				{ numRuns: 80 },
			);
		} finally {
			errorSpy.mockRestore();
		}
	});

	test('FrontmatterService stateful AST edits preserve BOM, EOL, comments, body, and YAML semantics', () => {
		const optKeyArb = fc.constantFrom('deck', 'model', 'custom_a', 'custom_b');
		const safeValArb = fc.oneof(
			fc.constantFrom('Math::Calc', 'Basic', '$x^2 + y^2$', '{{c1::ans}}', 'line1\nline2'),
			fc
				.string({ minLength: 1, maxLength: 20 })
				.filter((s) => !s.includes('\r') && s.trim().length > 0),
		);
		const fmCommandsArb = fc.commands(
			[
				fc.tuple(optKeyArb, safeValArb).map(([k, v]) => new SetKeyCmd(k, v)),
				fc.constantFrom('custom_a', 'custom_b').map((k) => new DeleteOptionalKeyCmd(k)),
				fc
					.tuple(fc.integer({ min: 1, max: 99999 }), fc.integer({ min: 1, max: 99999 }))
					.map(([n, c]) => new UpdateNestedAnkiCmd(String(n), String(c))),
				fc.constant(new AbortEditCmd()),
			],
			{ maxCommands: 12 },
		);

		fc.assert(
			fc.property(
				fc.constantFrom('', '\uFEFF'),
				fc.constantFrom('\n' as const, '\r\n' as const),
				fmCommandsArb,
				(bom, eol, cmds) => {
					const bodyRaw = `${eol}# Body Heading${eol}Untouched paragraph with --- inside.${eol}`;
					const initialText =
						bom +
						['---', '# keep-top', 'arete: true', 'deck: Math', '---'].join(eol) +
						bodyRaw;
					const setup = () => ({
						model: {
							bom,
							eol,
							bodyRaw,
							data: { arete: true, deck: 'Math' } as Record<string, unknown>,
						},
						real: { text: initialText },
					});
					fc.modelRun(setup, cmds);
				},
			),
			{ numRuns: 80 },
		);
	});

	test('StatsService deck tree satisfies conservation laws and recomputeProblematicCards preserves totals', () => {
		const deckArb = fc.constantFrom(
			'Math',
			'Math::Calc',
			'Math::Calc::Limits',
			'Physics',
			'Unknown',
		);
		const cardArb = (baseId: number): fc.Arbitrary<AnkiCardStats> =>
			fc.record({
				cardId: fc.constant(baseId),
				noteId: fc.constant(Math.floor(baseId / 2) + 1), // exercises shared noteId fallback!
				deckName: deckArb,
				due: fc.constant(0),
				reps: fc.integer({ min: 0, max: 50 }),
				averageTime: fc.integer({ min: 500, max: 20_000 }),
				lapses: fc.integer({ min: 0, max: 12 }),
				ease: fc.integer({ min: 1300, max: 2800 }),
				difficulty: fc.option(
					fc.double({ min: 0.1, max: 1.0, noNaN: true, noDefaultInfinity: true }),
					{ nil: undefined },
				),
				stability: fc.option(
					fc.double({ min: 0.5, max: 200, noNaN: true, noDefaultInfinity: true }),
					{ nil: undefined },
				),
				retrievability: fc.option(
					fc.double({ min: 0.1, max: 1.0, noNaN: true, noDefaultInfinity: true }),
					{ nil: undefined },
				),
			});

		const conceptsArb = fc.array(
			fc
				.tuple(
					deckArb,
					fc.array(fc.integer({ min: 1, max: 100 }), { minLength: 1, maxLength: 4 }),
				)
				.chain(([deck, seeds]) =>
					fc
						.tuple(...seeds.map((_, idx) => cardArb(idx + 10)))
						.map((cards): ConceptStats => {
							const cardStats: Record<number, AnkiCardStats> = {};
							let totalLapses = 0;
							let sumDifficulty = 0;
							let countDifficulty = 0;
							let sumStability = 0;
							let countStability = 0;
							let sumRetrievability = 0;
							let countRetrievability = 0;
							for (const c of cards) {
								cardStats[c.cardId] = c;
								cardStats[c.noteId] = c; // noteId fallback duplicate
								totalLapses += c.lapses;
								if (c.difficulty !== undefined) {
									sumDifficulty += c.difficulty;
									countDifficulty++;
								}
								if (c.stability !== undefined) {
									sumStability += c.stability;
									countStability++;
								}
								if (c.retrievability !== undefined) {
									sumRetrievability += c.retrievability;
									countRetrievability++;
								}
							}
							return {
								filePath: `dir/${deck.replace(/::/g, '_')}_${seeds[0]}.md`,
								fileName: `note_${seeds[0]}.md`,
								primaryDeck: deck,
								totalCards: cards.length,
								problematicCardsCount: 0,
								problematicCards: [],
								cardStats,
								totalLapses,
								score: 0,
								sumDifficulty,
								countDifficulty,
								sumStability,
								countStability,
								sumRetrievability,
								countRetrievability,
							};
						}),
				),
			{ minLength: 1, maxLength: 6 },
		);

		fc.assert(
			fc.property(
				conceptsArb,
				fc.constantFrom('fsrs' as const, 'sm2' as const),
				fc.integer({ min: 1, max: 10 }),
				fc.double({ min: 0.3, max: 0.95, noNaN: true, noDefaultInfinity: true }),
				fc.integer({ min: 1500, max: 2500 }),
				(rawConcepts, alg, lapseThresh, diffThresh, easeThresh) => {
					// Ensure unique filePaths so cache keys do not overwrite one another.
					const concepts = rawConcepts.map((c, idx) => ({
						...c,
						filePath: `dir/f${idx}.md`,
						fileName: `f${idx}.md`,
					}));
					const settings: AretePluginSettings = {
						...DEFAULT_SETTINGS,
						stats_algorithm: alg,
						stats_lapse_threshold: lapseThresh,
						stats_difficulty_threshold: diffThresh,
						stats_ease_threshold: easeThresh,
					};
					const stubSource: CardStatsSource = { getCardStats: async () => [] };
					const service = new StatsService({} as App, settings, stubSource, {
						concepts: Object.fromEntries(concepts.map((c) => [c.filePath, c])),
					});

					const beforeTotals = concepts.map((c) => [c.totalCards, c.totalLapses]);
					service.recomputeProblematicCards(settings);
					const afterConcepts = Object.values(service.getCache().concepts);
					expect(afterConcepts.map((c) => [c.totalCards, c.totalLapses])).toEqual(
						beforeTotals,
					);

					const tree = service.getAggregatedStats(afterConcepts);
					const totals = checkTreeConservation(tree);

					const expectedCards = afterConcepts.reduce((acc, c) => acc + c.totalCards, 0);
					const expectedUnique = afterConcepts.reduce(
						(acc, c) => acc + uniqueCardStats(c.cardStats).length,
						0,
					);
					const expectedLapses = afterConcepts.reduce((acc, c) => acc + c.totalLapses, 0);
					expect(totals.count).toBe(expectedCards);
					expect(totals.lapses).toBe(expectedLapses);
					expect(totals.stateSum).toBe(expectedUnique);

					// Global weighted difficulty average must match root.difficulty.
					const sumD = afterConcepts.reduce((acc, c) => acc + (c.sumDifficulty ?? 0), 0);
					const cntD = afterConcepts.reduce(
						(acc, c) => acc + (c.countDifficulty ?? 0),
						0,
					);
					if (cntD > 0) {
						expect(tree.difficulty).toBeCloseTo(sumD / cntD, 8);
					} else {
						expect(tree.difficulty).toBeNull();
					}
				},
			),
			{ numRuns: 100 },
		);
	});
});
