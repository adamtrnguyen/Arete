/**
 * Property-based and stateful `fast-check` verification for Obsidian application services:
 * - `CardParserService`: fast-path (`noCardsResult` / `scanFrontmatterLines`) equivalence with
 *   full `parseCards`, range ordering, AST span bounds, and BOM/CRLF/error resilience
 * - `DependencyResolver`: cyclic graph termination, center exclusion, exact BFS depth bounds,
 *   referential integrity, and stateful `fc.asyncModelRun` cache/invalidation races
 * - `TemplateRenderer`: collision-free filter expansion, HTML-escaped `<summary>` hints,
 *   right-to-left filter chaining, mode/DOM cleanup invariants, and stateful cache epochs
 */

import fc from 'fast-check';
import { App, Component, MarkdownRenderer } from 'obsidian';
import { CardParserService } from '@/application/services/CardParserService';
import { DependencyResolver } from '@/application/services/DependencyResolver';
import { TemplateRenderer } from '@/application/services/TemplateRenderer';
import { GraphExport, GraphSource } from '@/domain/graph/types';
import { AnkiModelSource } from '@/domain/ports';

// ---------------------------------------------------------------------------
// 1. CardParserService fast-path equivalence & structural invariants
// ---------------------------------------------------------------------------

function splitLinesPreserveNoEol(text: string): string[] {
	return text.split('\n');
}

const yamlLineArb = fc.oneof(
	fc.constant(''),
	fc.constant('# comment line'),
	fc.constant('arete: true'),
	fc.constant('arete: false'),
	fc.constant('deck: Math'),
	fc.constant('  nested: value'),
	fc.constant('cards:'),
	fc.constant('"cards":'),
	fc.constant("'cards':"),
	fc.constant('  cards:'),
	fc.constant('  - Front: Q'),
	fc.constant('    Back: A'),
	fc.constant('{cards: [{Front: Q, Back: A}]}'),
	fc.constant('&root {cards: [{Front: Q, Back: A}]}'),
	fc.constant('!!map {cards: [{Front: Q, Back: A}]}'),
	fc.constant('? cards'),
	fc.constant('---'),
	fc.constant('---   '),
	fc.constant('...'),
	fc.string({ maxLength: 30 }).map((s) => s.replace(/[\r\n]/g, '')),
);

const arbitraryDocArb = fc
	.record({
		bom: fc.boolean(),
		eol: fc.constantFrom('\n', '\r\n'),
		hasOpening: fc.boolean(),
		openingTrailing: fc.constantFrom('', ' ', '  '),
		fmLines: fc.array(yamlLineArb, { minLength: 0, maxLength: 8 }),
		hasClosing: fc.boolean(),
		bodyLines: fc.array(
			fc.oneof(
				fc.constant('Body text'),
				fc.constant('cards:'),
				fc.constant('---'),
				fc.string({ maxLength: 20 }).map((s) => s.replace(/[\r\n]/g, '')),
			),
			{ minLength: 0, maxLength: 5 },
		),
	})
	.map((cfg) => {
		const lines: string[] = [];
		if (cfg.hasOpening) {
			lines.push(`${cfg.bom ? '\uFEFF' : ''}---${cfg.openingTrailing}`);
		} else if (cfg.bom) {
			lines.push('\uFEFFNot frontmatter');
		}
		lines.push(...cfg.fmLines);
		if (cfg.hasClosing) {
			lines.push('---');
		}
		lines.push(...cfg.bodyLines);
		return lines.join(cfg.eol);
	});

const safeScalarArb = fc
	.string({
		unit: fc.constantFrom(...'abcdefghijklmnopqrstuvwxyz0123456789 _-'.split('')),
		minLength: 1,
		maxLength: 16,
	})
	.filter((s) => s.trim().length > 0);

const validCardDocArb = fc
	.record({
		bom: fc.boolean(),
		eol: fc.constantFrom('\n', '\r\n'),
		cards: fc.array(
			fc.record({
				front: safeScalarArb,
				back: safeScalarArb,
				nid: fc.option(fc.integer({ min: 1, max: 9_999_999 }), { nil: null }),
				cid: fc.option(fc.integer({ min: 1, max: 9_999_999 }), { nil: null }),
				extraField: fc.option(safeScalarArb, { nil: null }),
				requires: fc.array(safeScalarArb, { minLength: 0, maxLength: 2 }),
			}),
			{ minLength: 1, maxLength: 5 },
		),
		body: fc.string({ maxLength: 40 }).map((s) => s.replace(/\r/g, '')),
	})
	.map((cfg) => {
		const lines: string[] = [
			`${cfg.bom ? '\uFEFF' : ''}---`,
			'arete: true',
			'deck: Math',
			'cards:',
		];
		for (const c of cfg.cards) {
			lines.push(`  - Front: "${c.front}"`);
			lines.push(`    Back: "${c.back}"`);
			if (c.extraField !== null) {
				lines.push(`    Hint: "${c.extraField}"`);
			}
			if (c.requires.length > 0) {
				lines.push('    deps:');
				lines.push('      requires:');
				for (const r of c.requires) {
					lines.push(`        - "${r}"`);
				}
			}
			if (c.nid !== null || c.cid !== null) {
				lines.push('    anki:');
				if (c.nid !== null) lines.push(`      nid: ${c.nid}`);
				if (c.cid !== null) lines.push(`      cid: ${c.cid}`);
			}
		}
		lines.push('---');
		if (cfg.body) {
			lines.push(...cfg.body.split('\n'));
		}
		return {
			doc: lines.join(cfg.eol),
			cards: cfg.cards,
		};
	});

describe('CardParserService properties (fast-check)', () => {
	it('noCardsResult and scanFrontmatterLines agree identically with full parseCards', () => {
		fc.assert(
			fc.property(arbitraryDocArb, (doc) => {
				const lines = splitLinesPreserveNoEol(doc);
				const full = CardParserService.parseCards(doc);

				const fastNoCards = CardParserService.noCardsResult(lines);
				if (fastNoCards !== null) {
					expect(full).toEqual(fastNoCards);
				}

				const scan = CardParserService.scanFrontmatterLines(lines);
				if ('fastResult' in scan) {
					expect(full).toEqual(scan.fastResult);
				} else if (scan.closeLine !== null) {
					const prefix = lines.slice(0, scan.closeLine + 1).join('\n');
					expect(CardParserService.parseCards(prefix)).toEqual(full);
				}
			}),
			{ numRuns: 200 },
		);
	});

	it('produces strictly ordered ranges, accurate IDs, and in-bounds AST spans on valid multi-card docs', () => {
		fc.assert(
			fc.property(validCardDocArb, ({ doc, cards }) => {
				const parsed = CardParserService.parseCards(doc);
				expect(parsed.hasCards).toBe(true);
				expect(parsed.frontmatterEndLine).not.toBeNull();
				expect(parsed.ranges).toHaveLength(cards.length);

				let prevEnd = 0;
				for (let i = 0; i < cards.length; i++) {
					const range = parsed.ranges[i];
					expect(range.index).toBe(i);
					expect(range.startLine).toBeGreaterThan(prevEnd);
					expect(range.endLine).toBeGreaterThanOrEqual(range.startLine);
					expect(range.endLine).toBeLessThan(parsed.frontmatterEndLine!);
					expect(range.nid).toBe(cards[i].nid);
					expect(range.cid).toBe(cards[i].cid);

					for (const span of range.spans) {
						expect(span.from).toBeGreaterThanOrEqual(0);
						expect(span.to).toBeGreaterThan(span.from);
						expect(span.to).toBeLessThanOrEqual(doc.length);
						expect(doc.slice(span.from, span.to).trim().length).toBeGreaterThan(0);
					}
					prevEnd = range.endLine;
				}
			}),
			{ numRuns: 100 },
		);
	});
});

// ---------------------------------------------------------------------------
// 2. DependencyResolver graph invariants + async cache/invalidation machine
// ---------------------------------------------------------------------------

function bfsExact(
	start: string,
	depth: number,
	validNodes: Set<string>,
	adj: Map<string, Set<string>>,
): Set<string> {
	const result = new Set<string>();
	if (depth <= 0) return result;
	const visited = new Set<string>([start]);
	const queue: Array<[string, number]> = [[start, 0]];
	while (queue.length > 0) {
		const [u, d] = queue.shift()!;
		if (d >= depth) continue;
		for (const v of adj.get(u) ?? []) {
			if (!validNodes.has(v) || visited.has(v)) continue;
			visited.add(v);
			result.add(v);
			queue.push([v, d + 1]);
		}
	}
	return result;
}

const graphExportArb = fc.integer({ min: 1, max: 10 }).chain((n) => {
	const ids = Array.from({ length: n }, (_, i) => `c${i}`);
	const allTargetIds = [...ids, 'dangling_missing'];
	const edgeArb = fc.tuple(fc.constantFrom(...ids), fc.constantFrom(...allTargetIds));
	return fc.record({
		nodes: fc.tuple(
			...ids.map((id) =>
				fc.record({
					id: fc.constant(id),
					title: fc.constant(`Title ${id}`),
					file: fc.constantFrom('a.md', 'dir/b.md', 'dir/sub/c.md'),
					line: fc.integer({ min: 1, max: 50 }),
				}),
			),
		),
		requires: fc.array(edgeArb, { maxLength: 20 }),
		related: fc.array(edgeArb, { maxLength: 12 }),
		cycles: fc.array(fc.subarray(ids, { minLength: 1, maxLength: Math.min(4, n) }), {
			maxLength: 4,
		}),
		center: fc.constantFrom(...ids),
		depth: fc.integer({ min: -1, max: 5 }),
	});
});

describe('DependencyResolver properties & stateful concurrency (fast-check)', () => {
	it('preserves center exclusion, exact BFS depth, monotonicity, and referential integrity on cyclic graphs', async () => {
		await fc.assert(
			fc.asyncProperty(
				graphExportArb,
				async ({ nodes, requires, related, cycles, center, depth }) => {
					const graph: GraphExport = {
						nodes,
						requires,
						related,
						cycles,
						unresolved_refs: {},
						duplicate_ids: {},
						skipped_files: [],
					};
					const src: GraphSource = { fetchGraph: async () => graph };
					const resolver = new DependencyResolver(src, '/vault');
					await resolver.buildGraph();

					const validIds = new Set(nodes.map((n) => n.id));
					const reqAdj = new Map<string, Set<string>>();
					const revAdj = new Map<string, Set<string>>();
					for (const [u, v] of requires) {
						if (!reqAdj.has(u)) reqAdj.set(u, new Set());
						reqAdj.get(u)!.add(v);
						if (!revAdj.has(v)) revAdj.set(v, new Set());
						revAdj.get(v)!.add(u);
					}

					// Global graph invariants: file card counts partition nodes, all edges are valid.
					const global = resolver.getGlobalGraph();
					expect(global.cards).toHaveLength(nodes.length);
					const fileCardIds = global.files.flatMap((f) => f.cardIds);
					expect(fileCardIds.length).toBe(nodes.length);
					expect(new Set(fileCardIds)).toEqual(validIds);
					for (const f of global.files) {
						expect(f.cardCount).toBe(f.cardIds.length);
					}
					for (const e of [...global.requiresEdges, ...global.relatedEdges]) {
						expect(validIds.has(e.fromId)).toBe(true);
						expect(validIds.has(e.toId)).toBe(true);
					}

					// Local graph invariants: center never listed as own neighbor, exact BFS set,
					// monotonic growth with depth, and edge endpoints stay inside subgraph.
					const local = resolver.getLocalGraph(center, depth)!;
					expect(local).not.toBeNull();
					expect(local.center.id).toBe(center);

					const prereqSet = new Set(local.prerequisites.map((n) => n.id));
					const depSet = new Set(local.dependents.map((n) => n.id));
					const relSet = new Set(local.related.map((n) => n.id));

					expect(prereqSet.has(center)).toBe(false);
					expect(depSet.has(center)).toBe(false);
					expect(relSet.has(center)).toBe(false);

					expect(prereqSet).toEqual(bfsExact(center, depth, validIds, reqAdj));
					expect(depSet).toEqual(bfsExact(center, depth, validIds, revAdj));

					if (depth <= 0) {
						expect(local.prerequisites).toHaveLength(0);
						expect(local.dependents).toHaveLength(0);
					}

					const deeper = resolver.getLocalGraph(center, Math.max(0, depth) + 1)!;
					const deeperPrereqs = new Set(deeper.prerequisites.map((n) => n.id));
					const deeperDeps = new Set(deeper.dependents.map((n) => n.id));
					for (const id of prereqSet) expect(deeperPrereqs.has(id)).toBe(true);
					for (const id of depSet) expect(deeperDeps.has(id)).toBe(true);

					const subNodes = new Set([center, ...prereqSet, ...depSet, ...relSet]);
					for (const link of local.links) {
						expect(subNodes.has(link.fromId)).toBe(true);
						expect(subNodes.has(link.toId)).toBe(true);
					}
					expect(local.cycles).toEqual(cycles.filter((c) => c.includes(center)));
				},
			),
			{ numRuns: 100 },
		);
	});

	it('async stateful model: invalidate(), stale fetches, and failed fetch retries', async () => {
		interface DeferredFetch {
			id: number;
			versionAtStart: number;
			resolve: (g: GraphExport) => void;
			reject: (e: Error) => void;
		}
		interface ResolverModel {
			version: number;
			activeFetchId: number | null;
			loadedTag: string | null;
			inFlight: Map<number, { versionAtStart: number; tag: string }>;
			nextId: number;
			fetchCount: number;
		}
		class ResolverReal {
			readonly resolver: DependencyResolver;
			readonly pending = new Map<number, DeferredFetch>();
			readonly promises: Promise<unknown>[] = [];
			fetchCount = 0;

			constructor() {
				const src: GraphSource = {
					fetchGraph: () => {
						const id = ++this.fetchCount;
						const versionAtStart = this.resolver.version;
						return new Promise<GraphExport>((resolve, reject) => {
							this.pending.set(id, { id, versionAtStart, resolve, reject });
						});
					},
				};
				this.resolver = new DependencyResolver(src, '/vault');
			}

			currentTag(): string | null {
				const cards = this.resolver.getGlobalGraph().cards;
				return cards.length > 0 ? cards[0].id : null;
			}
		}

		const makeGraph = (tag: string): GraphExport => ({
			nodes: [{ id: tag, title: tag, file: `${tag}.md`, line: 1 }],
			requires: [],
			related: [],
			cycles: [],
			unresolved_refs: {},
			duplicate_ids: {},
			skipped_files: [],
		});

		const settleMicrotasks = async () => {
			for (let i = 0; i < 4; i++) await Promise.resolve();
		};

		class BuildCmd implements fc.AsyncCommand<ResolverModel, ResolverReal> {
			constructor(readonly force: boolean) {}
			check() {
				return true;
			}
			async run(m: ResolverModel, r: ResolverReal) {
				if (this.force) {
					m.version++;
					m.activeFetchId = null;
				}
				const needsNewFetch = m.activeFetchId === null;
				const p = r.resolver.buildGraph(this.force);
				p.catch(() => undefined);
				r.promises.push(p);
				if (needsNewFetch) {
					const id = ++m.nextId;
					m.fetchCount++;
					m.activeFetchId = id;
					m.inFlight.set(id, { versionAtStart: m.version, tag: `g${id}` });
				}
				expect(r.resolver.version).toBe(m.version);
				expect(r.fetchCount).toBe(m.fetchCount);
			}
			toString() {
				return `Build(force=${this.force})`;
			}
		}

		class InvalidateCmd implements fc.AsyncCommand<ResolverModel, ResolverReal> {
			check() {
				return true;
			}
			async run(m: ResolverModel, r: ResolverReal) {
				r.resolver.invalidate();
				m.version++;
				m.activeFetchId = null;
				expect(r.resolver.version).toBe(m.version);
			}
			toString() {
				return 'Invalidate';
			}
		}

		class FinishFetchCmd implements fc.AsyncCommand<ResolverModel, ResolverReal> {
			constructor(
				readonly pickOldest: boolean,
				readonly succeed: boolean,
			) {}
			check(m: Readonly<ResolverModel>) {
				return m.inFlight.size > 0;
			}
			async run(m: ResolverModel, r: ResolverReal) {
				const ids = Array.from(m.inFlight.keys());
				const id = this.pickOldest ? ids[0] : ids[ids.length - 1];
				const meta = m.inFlight.get(id)!;
				m.inFlight.delete(id);
				const deferred = r.pending.get(id)!;
				r.pending.delete(id);

				if (this.succeed) {
					deferred.resolve(makeGraph(meta.tag));
					if (meta.versionAtStart === m.version) {
						m.loadedTag = meta.tag;
					}
				} else {
					deferred.reject(new Error(`boom-${id}`));
					if (m.activeFetchId === id) {
						m.activeFetchId = null;
					}
				}
				await settleMicrotasks();
				expect(r.currentTag()).toBe(m.loadedTag);
			}
			toString() {
				return `FinishFetch(oldest=${this.pickOldest}, ok=${this.succeed})`;
			}
		}

		await fc.assert(
			fc.asyncProperty(
				fc.commands(
					[
						fc.boolean().map((f) => new BuildCmd(f)),
						fc.constant(new InvalidateCmd()),
						fc
							.tuple(fc.boolean(), fc.boolean())
							.map(([o, s]) => new FinishFetchCmd(o, s)),
					],
					{ maxCommands: 25 },
				),
				async (cmds) => {
					const setup = () => ({
						model: {
							version: 0,
							activeFetchId: null,
							loadedTag: null,
							inFlight: new Map<number, { versionAtStart: number; tag: string }>(),
							nextId: 0,
							fetchCount: 0,
						},
						real: new ResolverReal(),
					});
					await fc.asyncModelRun(setup, cmds);
				},
			),
			{ numRuns: 50 },
		);
	});
});

// ---------------------------------------------------------------------------
// 3. TemplateRenderer filter, HTML-escaping, DOM cleanup & stateful cache tests
// ---------------------------------------------------------------------------

function makeFakeDoc(): { doc: Document; bodyChildren: any[] } {
	const bodyChildren: any[] = [];
	const doc = {
		createElement: () => ({ className: '', innerHTML: '' }),
		body: {
			appendChild: (el: any) => {
				bodyChildren.push(el);
			},
			removeChild: (el: any) => {
				const idx = bodyChildren.indexOf(el);
				if (idx >= 0) bodyChildren.splice(idx, 1);
			},
		},
	} as unknown as Document;
	return { doc, bodyChildren };
}

describe('TemplateRenderer properties & stateful cache (fast-check)', () => {
	const mockApp = {} as App;
	const baseOpts = (doc: Document) => ({
		sourcePath: 'Card.md',
		component: {} as Component,
		doc,
	});

	it('distinct field names (punctuation, spaces, Unicode, HTML chars) never collide and escape <summary>', async () => {
		const fieldNameArb = fc.constantFrom(
			'Back Extra',
			'Back-Extra',
			'Back_Extra',
			'日本語',
			'中文',
			'Hint<img src=x>',
			'A&B"C',
		);
		const valArb = fc
			.string({
				unit: fc.constantFrom(...'abcdefghijklmnopqrstuvwxyz0123456789 '.split('')),
				minLength: 3,
				maxLength: 14,
			})
			.filter((s) => s.trim().length >= 3);

		await fc.assert(
			fc.asyncProperty(
				fc.tuple(fieldNameArb, fieldNameArb).filter(([a, b]) => a !== b),
				valArb,
				valArb,
				fc.constantFrom<'obsidian' | 'anki'>('obsidian', 'anki'),
				async ([f1, f2], v1, v2, mode) => {
					const { doc, bodyChildren } = makeFakeDoc();
					const repo: AnkiModelSource = {
						modelStyling: async () => '.card {}',
						modelTemplates: async () => ({
							'Card 1': {
								Front: `{{hint:${f1}}}|{{hint:${f2}}}`,
								Back: '{{FrontSide}}',
							},
						}),
					};
					(MarkdownRenderer.render as jest.Mock).mockImplementation(
						async (_app, val: string, el: { innerHTML: string }) => {
							el.innerHTML = val;
						},
					);

					const renderer = new TemplateRenderer(mockApp, repo);
					renderer.setMode(mode);
					const res = await renderer.render(
						'Basic',
						'Front',
						{ [f1]: `V1_${v1}`, [f2]: `V2_${v2}` },
						baseOpts(doc),
					);
					expect(res).not.toBeNull();
					// Both distinct field values survive without derived-key collisions.
					expect(res!.html).toContain(`V1_${v1}`);
					expect(res!.html).toContain(`V2_${v2}`);
					// Unescaped raw `<` or `"` from a field name never leaks into <summary>.
					const summaries = Array.from(
						res!.html.matchAll(/<summary>([\s\S]*?)<\/summary>/g),
					).map((m) => m[1]);
					expect(summaries).toHaveLength(2);
					for (const s of summaries) {
						expect(s).not.toContain('<');
						expect(s).not.toContain('>');
						expect(s).not.toContain('"');
					}
					expect(bodyChildren).toHaveLength(0);
				},
			),
			{ numRuns: 60 },
		);
	});

	it('applies chained filters right-to-left, respects mode, skips unused fields, and cleans DOM on render errors', async () => {
		const wordArb = fc.string({
			unit: fc.constantFrom(...'abcdefghijklmnopqrstuvwxyz0123456789'.split('')),
			minLength: 2,
			maxLength: 10,
		});

		await fc.assert(
			fc.asyncProperty(
				wordArb,
				wordArb,
				fc.constantFrom<'Front' | 'Back'>('Front', 'Back'),
				fc.constantFrom<'obsidian' | 'anki'>('obsidian', 'anki'),
				fc.boolean(),
				async (answer, unusedVal, side, mode, shouldThrow) => {
					const { doc, bodyChildren } = makeFakeDoc();
					const repo: AnkiModelSource = {
						modelStyling: async () => '.card {}',
						modelTemplates: async () => ({
							'Card 1': {
								Front: '{{text:cloze:Text}}|{{type:Answer}}',
								Back: '{{text:cloze:Text}}|{{type:Answer}}',
							},
						}),
					};
					const renderedInputs: string[] = [];
					(MarkdownRenderer.render as jest.Mock).mockReset();
					(MarkdownRenderer.render as jest.Mock).mockImplementation(
						async (_app, val: string, el: { innerHTML: string }) => {
							renderedInputs.push(val);
							if (shouldThrow) throw new Error('render boom');
							el.innerHTML = val;
						},
					);

					const renderer = new TemplateRenderer(mockApp, repo);
					renderer.setMode(mode);
					const fields = {
						Text: `Before {{c1::${answer}}} after`,
						Answer: answer,
						UnusedSecret: `UNUSED_${unusedVal}`,
					};

					if (mode === 'obsidian' && shouldThrow) {
						await expect(
							renderer.render('Cloze', side, fields, baseOpts(doc)),
						).rejects.toThrow('render boom');
						// Even on exception, every temporary `.arete-hidden` div is cleaned up.
						expect(bodyChildren).toHaveLength(0);
						return;
					}

					const res = await renderer.render('Cloze', side, fields, baseOpts(doc));
					expect(res).not.toBeNull();
					expect(bodyChildren).toHaveLength(0);

					// `text:cloze:Text` resolves cloze first, then strips HTML tags.
					expect(res!.html).not.toContain('<span class="cloze');
					if (side === 'Front') {
						expect(res!.html).toContain('[...]');
						expect(res!.html).toContain('arete-type-answer');
					} else {
						expect(res!.html).toContain(answer);
						expect(res!.html).not.toContain('arete-type-answer');
					}

					// Mode & unused-field isolation.
					if (mode === 'anki') {
						expect(renderedInputs).toHaveLength(0);
					} else {
						expect(renderedInputs.some((v) => v.includes(`UNUSED_${unusedVal}`))).toBe(
							false,
						);
					}
				},
			),
			{ numRuns: 60 },
		);
	});

	it('async stateful model: clearModelCache() drops stale in-flight loads and failed loads retry', async () => {
		interface DeferredLoad {
			id: number;
			model: string;
			epochAtStart: number;
			resolve: (css: string) => void;
			reject: (err: Error) => void;
		}
		interface CacheModel {
			epoch: number;
			cachedCss: Map<string, string>;
			inFlightByModel: Map<string, number>;
			loads: Map<number, { model: string; epochAtStart: number; css: string }>;
			nextId: number;
		}
		class CacheReal {
			readonly renderer: TemplateRenderer;
			readonly pending = new Map<number, DeferredLoad>();
			nextId = 0;

			constructor() {
				const repo: AnkiModelSource = {
					modelStyling: (modelName: string) => {
						const id = ++this.nextId;
						return new Promise<string>((resolve, reject) => {
							this.pending.set(id, {
								id,
								model: modelName,
								epochAtStart: -1,
								resolve,
								reject,
							});
						});
					},
					modelTemplates: async (modelName: string) => ({
						'Card 1': { Front: `{{Front}}-${modelName}`, Back: '{{Back}}' },
					}),
				};
				this.renderer = new TemplateRenderer(mockApp, repo);
				this.renderer.setMode('anki');
			}
		}

		const settle = async () => {
			for (let i = 0; i < 6; i++) await Promise.resolve();
		};

		class PreloadCmd implements fc.AsyncCommand<CacheModel, CacheReal> {
			constructor(readonly modelName: string) {}
			check() {
				return true;
			}
			async run(m: CacheModel, r: CacheReal) {
				const p = r.renderer.preloadModel(this.modelName);
				p.catch(() => undefined);
				if (!m.cachedCss.has(this.modelName) && !m.inFlightByModel.has(this.modelName)) {
					const id = ++m.nextId;
					m.inFlightByModel.set(this.modelName, id);
					m.loads.set(id, {
						model: this.modelName,
						epochAtStart: m.epoch,
						css: `.v${id} {}`,
					});
				}
				await settle();
			}
			toString() {
				return `Preload(${this.modelName})`;
			}
		}

		class ClearCmd implements fc.AsyncCommand<CacheModel, CacheReal> {
			check() {
				return true;
			}
			async run(m: CacheModel, r: CacheReal) {
				r.renderer.clearModelCache();
				m.epoch++;
				m.cachedCss.clear();
				m.inFlightByModel.clear();
			}
			toString() {
				return 'ClearCache';
			}
		}

		class CompleteLoadCmd implements fc.AsyncCommand<CacheModel, CacheReal> {
			constructor(readonly succeed: boolean) {}
			check(m: Readonly<CacheModel>) {
				return m.loads.size > 0;
			}
			async run(m: CacheModel, r: CacheReal) {
				// TemplateRenderer serializes per repo queue, so the oldest pending load is active.
				const [id] = Array.from(m.loads.keys());
				const meta = m.loads.get(id)!;
				const deferred = r.pending.get(id);
				if (!deferred) return;
				m.loads.delete(id);
				r.pending.delete(id);

				if (this.succeed) {
					deferred.resolve(meta.css);
					if (meta.epochAtStart === m.epoch) {
						m.cachedCss.set(meta.model, meta.css);
					}
				} else {
					deferred.reject(new Error(`load-fail-${id}`));
				}
				if (m.inFlightByModel.get(meta.model) === id) {
					m.inFlightByModel.delete(meta.model);
				}
				await settle();

				// Verify any cached model serves the exact expected CSS without triggering a new fetch.
				const { doc } = makeFakeDoc();
				for (const [modelName, expectedCss] of m.cachedCss) {
					const before = r.nextId;
					const out = await r.renderer.render(
						modelName,
						'Front',
						{ Front: 'Q' },
						baseOpts(doc),
					);
					expect(r.nextId).toBe(before);
					expect(out?.css).toBe(expectedCss);
				}
			}
			toString() {
				return `CompleteLoad(ok=${this.succeed})`;
			}
		}

		await fc.assert(
			fc.asyncProperty(
				fc.commands(
					[
						fc.constantFrom('Basic', 'Cloze').map((m) => new PreloadCmd(m)),
						fc.constant(new ClearCmd()),
						fc.boolean().map((ok) => new CompleteLoadCmd(ok)),
					],
					{ maxCommands: 20 },
				),
				async (cmds) => {
					const setup = () => ({
						model: {
							epoch: 0,
							cachedCss: new Map<string, string>(),
							inFlightByModel: new Map<string, number>(),
							loads: new Map<
								number,
								{ model: string; epochAtStart: number; css: string }
							>(),
							nextId: 0,
						},
						real: new CacheReal(),
					});
					await fc.asyncModelRun(setup, cmds);
				},
			),
			{ numRuns: 40 },
		);
	});
});
