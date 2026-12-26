import { App } from 'obsidian';
import AretePlugin from '@/main';

jest.mock('@infrastructure/arete/SyncService');
jest.mock('@infrastructure/arete/CheckService');

describe('plugin load', () => {
	let layoutReady: (() => void) | null;
	let plugin: AretePlugin;

	const load = async (data: Record<string, unknown>) => {
		jest.clearAllMocks();
		layoutReady = null;
		const app = new App();
		(app.workspace.onLayoutReady as jest.Mock).mockImplementation((cb) => {
			layoutReady = cb;
		});
		plugin = new AretePlugin(app, { dir: 'test-plugin-dir' } as any);
		plugin.loadData = jest.fn().mockResolvedValue(data);
		await plugin.onload();
	};

	test('waits for the layout, then refreshes stats exactly once', async () => {
		await load({});
		const refresh = jest.spyOn(plugin.statsService, 'refreshStats').mockResolvedValue([]);
		expect(refresh).not.toHaveBeenCalled();

		layoutReady!();
		expect(refresh).toHaveBeenCalledTimes(1);
	});

	test('a data.json from a release with the server keeps its settings, minus the server ones', async () => {
		await load({
			execution_mode: 'server',
			server_port: 9000,
			server_reload: true,
			backend: 'direct',
		});

		expect(plugin.settings).not.toHaveProperty('execution_mode');
		expect(plugin.settings).not.toHaveProperty('server_port');
		expect(plugin.settings).not.toHaveProperty('server_reload');
		expect(plugin.settings.backend).toBe('direct');
	});

	test('initializes statsCache on fresh install and persists it to stats-cache.json without bloating data.json', async () => {
		await load({});
		expect(plugin.statsCache).toEqual({ concepts: {} });
		expect(plugin.statsService.getCache()).toBe(plugin.statsCache);

		const saveData = jest.fn().mockResolvedValue(undefined);
		plugin.saveData = saveData;
		const writeSpy = plugin.app.vault.adapter.write as jest.Mock;
		writeSpy.mockClear();
		const refreshedConcept = { filePath: 'A.md', totalCards: 1 } as any;
		jest.spyOn(plugin.statsService, 'refreshStats').mockImplementation(async () => {
			plugin.statsService.getCache().concepts['A.md'] = refreshedConcept;
			return [refreshedConcept];
		});

		layoutReady!();
		await new Promise((r) => setImmediate(r));

		expect(saveData).not.toHaveBeenCalled();
		expect(writeSpy).toHaveBeenCalledWith(
			'test-plugin-dir/stats-cache.json',
			JSON.stringify({ concepts: { 'A.md': refreshedConcept } }),
		);
	});

	test('migrates legacy statsCache from data.json into stats-cache.json and slims data.json', async () => {
		const legacyConcept = {
			filePath: 'Legacy.md',
			fileName: 'Legacy.md',
			primaryDeck: 'Math',
			totalCards: 1,
			problematicCardsCount: 0,
			problematicCards: [],
			cardStats: {
				10: {
					cardId: 10,
					noteId: 10,
					lapses: 0,
					ease: 2500,
					deckName: 'Math',
					due: 0,
					reps: 1,
					averageTime: 1000,
				},
			},
			totalLapses: 0,
			score: 0,
		};
		const app = new App();
		(app.workspace.onLayoutReady as jest.Mock).mockImplementation(() => {});
		plugin = new AretePlugin(app, { dir: 'test-plugin-dir' } as any);
		plugin.loadData = jest.fn().mockResolvedValue({
			backend: 'direct',
			statsCache: { concepts: { 'Legacy.md': legacyConcept } },
		});
		const saveData = jest.fn().mockResolvedValue(undefined);
		plugin.saveData = saveData;

		await plugin.onload();

		expect(plugin.statsCache.concepts['Legacy.md']?.totalCards).toBe(1);
		expect(app.vault.adapter.write).toHaveBeenCalledWith(
			'test-plugin-dir/stats-cache.json',
			expect.stringContaining('Legacy.md'),
		);
		expect(saveData).toHaveBeenCalledTimes(1);
		expect(saveData.mock.calls[0][0]).not.toHaveProperty('statsCache');
	});
});
