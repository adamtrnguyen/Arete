import { App, TFile } from 'obsidian';
import { formatYamlScalar, parseAnkiId } from '@/domain/frontmatter';
import { AretePluginSettings } from '@/domain/settings';
import { CardStatsSource } from '@/domain/ports';

import type {
	AnkiCardStats,
	ConceptStats,
	ProblematicCard,
	StatsNode,
	StatsCache,
	SyncedCardState,
} from '@/domain/stats';
import {
	cardState,
	emptyCardStateCounts,
	metricStates,
	shouldReplaceNoteFallback,
	uniqueCardStats,
} from '@/domain/stats';
import { debugLog } from '@/domain/debugLog';

export class StatsService {
	app: App;
	settings: AretePluginSettings;
	cache: StatsCache;
	private client: CardStatsSource;

	constructor(
		app: App,
		settings: AretePluginSettings,
		client: CardStatsSource,
		initialCache?: StatsCache,
	) {
		this.app = app;
		this.settings = settings;
		this.client = client;
		this.cache = initialCache || { concepts: {} };
	}

	getCache(): StatsCache {
		return this.cache;
	}

	clearCache(): void {
		this.cache = { concepts: {} };
	}

	private isProblematicCard(stat: AnkiCardStats): boolean {
		const states = metricStates(stat, this.settings);
		if (states.lapses === 'error') return true;
		if (this.settings.stats_algorithm === 'fsrs') {
			return states.difficulty === 'error' && stat.difficulty != null;
		}
		return states.ease === 'warning';
	}

	/**
	 * Re-evaluate each cached concept's problematic cards and score under the current
	 * threshold settings without re-fetching from Anki.
	 */
	recomputeProblematicCards(settings: AretePluginSettings = this.settings): void {
		this.settings = settings;
		for (const concept of Object.values(this.cache.concepts)) {
			const problematic: ProblematicCard[] = [];
			for (const stat of uniqueCardStats(concept.cardStats ?? {})) {
				if (this.isProblematicCard(stat)) {
					problematic.push({
						front: stat.front ?? 'Unknown',
						cardId: stat.cardId,
						noteId: stat.noteId,
						lapses: stat.lapses,
						ease: stat.ease,
						difficulty: stat.difficulty,
					});
				}
			}

			concept.problematicCards = problematic;
			concept.problematicCardsCount = problematic.length;
			concept.score = concept.totalCards > 0 ? problematic.length / concept.totalCards : 0;
		}
	}

	private scanVaultCardNids(): {
		nidMap: Map<number, { file: TFile; index: number; front: string }>;
		conceptMap: Record<string, ConceptStats>;
		conceptDeckCounts: Record<string, Record<string, number>>;
	} {
		const nidMap = new Map<number, { file: TFile; index: number; front: string }>();
		const conceptMap: Record<string, ConceptStats> = {};
		const conceptDeckCounts: Record<string, Record<string, number>> = {};

		for (const file of this.app.vault.getMarkdownFiles()) {
			const cache = this.app.metadataCache.getFileCache(file);
			const cards = cache?.frontmatter?.arete === true ? cache.frontmatter.cards : undefined;
			if (!Array.isArray(cards) || cards.length === 0) continue;

			conceptMap[file.path] = {
				filePath: file.path,
				fileName: file.name,
				primaryDeck: cache?.frontmatter?.deck || 'Unknown',
				totalCards: 0,
				problematicCardsCount: 0,
				problematicCards: [],
				cardStats: {},
				totalLapses: 0,
				score: 0,
				sumDifficulty: 0,
				countDifficulty: 0,
				sumStability: 0,
				countStability: 0,
				sumRetrievability: 0,
				countRetrievability: 0,
			};
			conceptDeckCounts[file.path] = {};

			cards.forEach((card: any, index: number) => {
				if (!card) return;
				const nid = parseAnkiId(card.anki?.nid);
				if (nid === null) return;
				nidMap.set(nid, {
					file,
					index,
					front: formatYamlScalar(card.Front) ?? formatYamlScalar(card.Text) ?? 'Unknown',
				});
			});
		}
		return { nidMap, conceptMap, conceptDeckCounts };
	}

	private recordCardStat(
		concept: ConceptStats,
		deckCounts: Record<string, number>,
		stat: AnkiCardStats,
		front: string,
	): void {
		stat.front = front;
		concept.cardStats[stat.cardId] = stat;
		const existing = concept.cardStats[stat.noteId];
		if (!existing || shouldReplaceNoteFallback(existing, stat, this.settings.stats_algorithm)) {
			concept.cardStats[stat.noteId] = stat;
		}
		concept.totalCards++;
		concept.totalLapses += stat.lapses;
		if (stat.difficulty != null) {
			concept.sumDifficulty = (concept.sumDifficulty || 0) + stat.difficulty;
			concept.countDifficulty = (concept.countDifficulty || 0) + 1;
		}
		if (stat.stability != null) {
			concept.sumStability = (concept.sumStability || 0) + stat.stability;
			concept.countStability = (concept.countStability || 0) + 1;
		}
		if (stat.retrievability != null) {
			concept.sumRetrievability = (concept.sumRetrievability || 0) + stat.retrievability;
			concept.countRetrievability = (concept.countRetrievability || 0) + 1;
		}
		const deck = stat.deckName || 'Default';
		deckCounts[deck] = (deckCounts[deck] || 0) + 1;
		if (this.isProblematicCard(stat)) {
			concept.problematicCardsCount++;
			concept.problematicCards.push({
				front,
				cardId: stat.cardId,
				noteId: stat.noteId,
				lapses: stat.lapses,
				ease: stat.ease,
				difficulty: stat.difficulty,
			});
		}
	}

	private pickPrimaryDeck(decks: Record<string, number>): string {
		let maxCount = 0;
		let primary = 'Unknown';
		for (const deck in decks) {
			if (decks[deck] > maxCount) {
				maxCount = decks[deck];
				primary = deck;
			}
		}
		return primary;
	}

	async refreshStats(): Promise<ConceptStats[]> {
		const { nidMap, conceptMap, conceptDeckCounts } = this.scanVaultCardNids();
		if (nidMap.size === 0) {
			debugLog('[Arete] No linked Anki cards found in vault.');
			this.cache.concepts = {};
			return [];
		}

		const cardStats = await this.fetchAnkiCardStats(Array.from(nidMap.keys()));
		for (const stat of cardStats) {
			const meta = nidMap.get(stat.noteId);
			if (!meta) continue;
			const concept = conceptMap[meta.file.path];
			if (!concept) continue;
			this.recordCardStat(concept, conceptDeckCounts[meta.file.path], stat, meta.front);
		}

		const results: ConceptStats[] = [];
		for (const key in conceptMap) {
			const c = conceptMap[key];
			if (c.totalCards > 0) {
				c.score = c.problematicCardsCount / c.totalCards;
				if (c.primaryDeck === 'Unknown') {
					c.primaryDeck = this.pickPrimaryDeck(conceptDeckCounts[key]);
				}
			}
			results.push(c);
		}

		this.cache.concepts = conceptMap;
		return results.sort((a, b) => b.score - a.score);
	}

	getAggregatedStats(concepts: ConceptStats[]): StatsNode {
		// 1. Create Root
		const root: StatsNode = {
			title: 'Vault',
			filePath: '',
			deckName: 'All',
			isLeaf: false,
			children: [],
			count: 0,
			lapses: 0,
			difficulty: null,
			stability: null,
			retrievability: null,
			stateCounts: emptyCardStateCounts(),
			problematicCount: 0,
			score: 0,
		};

		// 2. Build Tree Structure
		// Map deck names to nodes for quick lookup
		const deckMap = new Map<string, StatsNode>();
		const leafMetricCounts = new WeakMap<
			StatsNode,
			{ diff: number; stab: number; ret: number }
		>();
		deckMap.set('All', root); // 'All' concept is abstract root

		for (const c of concepts) {
			// Determine deck hierarchy
			const deckPath =
				c.primaryDeck && c.primaryDeck !== 'Unknown' ? c.primaryDeck : 'Default';
			const parts = deckPath.split('::');

			let currentPath = '';
			let parent = root;

			// Traverse/Create Deck Nodes
			for (const part of parts) {
				const fullPath = currentPath ? `${currentPath}::${part}` : part;

				if (!deckMap.has(fullPath)) {
					const deckNode: StatsNode = {
						title: part,
						filePath: '', // Folder
						deckName: fullPath,
						isLeaf: false,
						children: [],
						count: 0,
						lapses: 0,
						difficulty: null,
						stability: null,
						retrievability: null,
						stateCounts: emptyCardStateCounts(),
						problematicCount: 0,
						score: 0,
					};
					parent.children.push(deckNode);
					deckMap.set(fullPath, deckNode);
					parent = deckNode;
				} else {
					parent = deckMap.get(fullPath)!;
				}
				currentPath = fullPath;
			}

			// Add File Node (Leaf) to the specific deck
			const diffCount = c.countDifficulty || 0;
			const stabCount = c.countStability || 0;
			const retCount = c.countRetrievability || 0;
			const diff = diffCount > 0 ? (c.sumDifficulty || 0) / diffCount : null;
			const stab = stabCount > 0 ? (c.sumStability || 0) / stabCount : null;
			const ret = retCount > 0 ? (c.sumRetrievability || 0) / retCount : null;

			// Each card is judged once, with the same function the gutter uses.
			const stateCounts = emptyCardStateCounts();
			for (const card of uniqueCardStats(c.cardStats)) {
				const { state } = cardState(card, true, this.settings);
				if (state !== 'muted') stateCounts[state]++;
			}

			const leaf: StatsNode = {
				title: c.fileName.replace(/\.md$/, ''),
				filePath: c.filePath,
				deckName: currentPath,
				isLeaf: true,
				children: [],
				count: c.totalCards,
				lapses: c.totalLapses,
				difficulty: diff,
				stability: stab,
				retrievability: ret,
				stateCounts,
				problematicCount: c.problematicCardsCount,
				score: c.score,
			};
			leafMetricCounts.set(leaf, { diff: diffCount, stab: stabCount, ret: retCount });
			parent.children.push(leaf);
		}

		// 3. Aggregate Metrics (Post-Order Traversal)
		this.aggregateNode(root, leafMetricCounts);

		// 4. Sort (Optional: by score or name)
		this.sortTree(root);

		return root;
	}

	private aggregateNode(
		node: StatsNode,
		leafMetricCounts: WeakMap<StatsNode, { diff: number; stab: number; ret: number }>,
	): { diff: number; stab: number; ret: number } {
		if (node.isLeaf) {
			return leafMetricCounts.get(node) ?? { diff: 0, stab: 0, ret: 0 };
		}

		let sumDiff = 0,
			countDiff = 0;
		let sumStab = 0,
			countStab = 0;
		let sumRet = 0,
			countRet = 0;

		for (const child of node.children) {
			const childCounts = this.aggregateNode(child, leafMetricCounts);

			node.count += child.count;
			node.lapses += child.lapses;
			for (const key of Object.keys(node.stateCounts) as SyncedCardState[]) {
				node.stateCounts[key] += child.stateCounts[key];
			}
			node.problematicCount += child.problematicCount;

			if (child.difficulty !== null && childCounts.diff > 0) {
				sumDiff += child.difficulty * childCounts.diff;
				countDiff += childCounts.diff;
			}
			if (child.stability !== null && childCounts.stab > 0) {
				sumStab += child.stability * childCounts.stab;
				countStab += childCounts.stab;
			}
			if (child.retrievability !== null && childCounts.ret > 0) {
				sumRet += child.retrievability * childCounts.ret;
				countRet += childCounts.ret;
			}
		}

		if (countDiff > 0) node.difficulty = sumDiff / countDiff;
		if (countStab > 0) node.stability = sumStab / countStab;
		if (countRet > 0) node.retrievability = sumRet / countRet;

		// Score based on density of issues
		if (node.count > 0) node.score = node.problematicCount / node.count;

		return { diff: countDiff, stab: countStab, ret: countRet };
	}

	private sortTree(node: StatsNode) {
		if (node.isLeaf) return;
		// Sort by Score Descending
		node.children.sort((a, b) => b.score - a.score);

		for (const child of node.children) {
			this.sortTree(child);
		}
	}

	async fetchAnkiCardStats(nids: number[]): Promise<AnkiCardStats[]> {
		let data: unknown;
		try {
			data = await this.client.getCardStats(nids);
		} catch (e) {
			console.error('[Arete] Failed to fetch stats via AreteClient:', e);
			throw e;
		}

		if (!Array.isArray(data)) {
			console.error('[Arete] Unexpected stats response format:', data);
			throw new Error('Unexpected stats response format.');
		}

		// Map snake_case (Python) to camelCase (TS)
		// difficulty arrives normalized 0..1; views scale it with difficultyOutOfTen
		return data.map((d: any) => ({
			cardId: d.card_id,
			noteId: d.note_id,
			lapses: d.lapses,
			ease: d.ease,
			difficulty: d.difficulty, // 0..1
			deckName: d.deck_name,
			due: d.due,
			reps: d.reps,
			averageTime: d.average_time_ms, // Updated field name
			front: d.front,
			// Enriched fields mapping (only for FSRS)
			stability: d.stability,
			decay: d.decay,
			retrievability: d.current_retrievability,
			daysOverdue: d.days_overdue,
			lapseRate: d.lapse_rate,
			intervalGrowth: d.interval_growth,
			pressFatigue: d.press_fatigue,
			scheduleAdherence: d.schedule_adherence,
			isOverlearning: d.is_overlearning,
			answerDistribution: d.answer_distribution,
			desiredRetention: d.desired_retention,
		}));
	}
}
