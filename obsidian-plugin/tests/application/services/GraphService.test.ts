import { App, TFile, Notice } from 'obsidian';
import { parseDocument } from 'yaml';
import { GraphService } from '@application/services/GraphService';
import { splitFrontmatter } from '@/domain/frontmatter';

function wireVaultProcess(app: App, initialContent: string) {
	let content = initialContent;
	(app.vault.process as jest.Mock).mockImplementation(
		async (_file: TFile, fn: (data: string) => string) => {
			content = fn(content);
			return content;
		},
	);
	return {
		getContent: () => content,
		getFrontmatter: () => {
			const split = splitFrontmatter(content);
			if (!split || split.status !== 'closed') return {};
			return parseDocument(split.raw).toJSON() ?? {};
		},
	};
}

describe('GraphService', () => {
	let service: GraphService;
	let app: App;
	let settings: any;

	beforeEach(() => {
		jest.clearAllMocks();
		app = new App();
		settings = {
			graph_coloring_enabled: true,
			graph_tag_prefix: 'arete/retention',
		};
		service = new GraphService(app, settings);
	});

	test('calculateRetentionState returns correct levels', () => {
		expect(service.calculateRetentionState({ score: 0.05 } as any)).toBe('high');
		expect(service.calculateRetentionState({ score: 0.15 } as any)).toBe('med');
		expect(service.calculateRetentionState({ score: 0.25 } as any)).toBe('low');
	});

	test('updateGraphTags adds tag to frontmatter while preserving YAML comments and block scalars', async () => {
		const file = { path: 'test.md' } as TFile;
		const stats = { score: 0.25 } as any; // low
		const store = wireVaultProcess(
			app,
			[
				'---',
				'# keep this top comment',
				'arete: true',
				'tags:',
				'  - existing',
				'cards:',
				'  # keep card comment',
				'  - Front: |-',
				'      What is $\\alpha$?',
				'    Back: A',
				'---',
				'Body text',
			].join('\n'),
		);

		const changed = await service.updateGraphTags(file, stats);
		expect(changed).toBe(true);
		expect(app.vault.process).toHaveBeenCalledTimes(1);
		const fm = store.getFrontmatter();
		expect(fm.tags).toContain('arete/retention/low');
		expect(fm.tags).not.toContain('arete/retention/high');
		expect(fm.tags).toContain('existing');
		// Comments and |- block scalars survive intact
		expect(store.getContent()).toContain('# keep this top comment');
		expect(store.getContent()).toContain('# keep card comment');
		expect(store.getContent()).toContain('Front: |-');
		expect(store.getContent()).toContain('What is $\\alpha$?');
	});

	test('updateGraphTags handles string tags', async () => {
		const file = { path: 'test.md' } as TFile;
		const stats = { score: 0.05 } as any; // high
		const store = wireVaultProcess(app, '---\ntags: single-string\n---\n');

		await service.updateGraphTags(file, stats);
		expect(store.getFrontmatter().tags).toEqual(['single-string', 'arete/retention/high']);
	});

	test('updateGraphTags returns early if disabled', async () => {
		settings.graph_coloring_enabled = false;
		await service.updateGraphTags({} as any, {} as any);
		expect(app.vault.process).not.toHaveBeenCalled();
	});

	test('clearGraphTags removes prefix matching tags', async () => {
		const file = { path: 'test.md' } as TFile;
		const store = wireVaultProcess(
			app,
			'---\ntags:\n  - arete/retention/high\n  - other\n---\n',
		);

		await service.clearGraphTags(file);
		expect(store.getFrontmatter().tags).toEqual(['other']);
	});

	test('clearGraphTags handles string tags', async () => {
		const file = { path: 'test.md' } as TFile;
		const store = wireVaultProcess(app, '---\ntags: arete/retention/high\n---\n');

		await service.clearGraphTags(file);
		expect(store.getFrontmatter().tags).toEqual([]);
	});

	test('clearAllTags iterates through vault markdown files', async () => {
		const files = [{ path: '1.md' }, { path: '2.md' }] as TFile[];
		(app.vault.getMarkdownFiles as jest.Mock).mockReturnValue(files);
		service.clearGraphTags = jest.fn().mockResolvedValue(true);

		await service.clearAllTags();
		expect(service.clearGraphTags).toHaveBeenCalledTimes(2);
		expect(Notice).toHaveBeenCalledWith(expect.stringContaining('Cleared tags from 2 files'));
	});

	test('updateSettings updates internal settings', () => {
		const newSettings = { ...settings, graph_tag_prefix: 'new/prefix' };
		service.updateSettings(newSettings);
		expect(service.settings.graph_tag_prefix).toBe('new/prefix');
	});

	test('ignores empty or whitespace graph_tag_prefix without wiping tags', async () => {
		settings.graph_tag_prefix = '   ';
		const file = { path: 'test.md' } as TFile;
		await service.updateGraphTags(file, { score: 0.25 } as any);
		await service.clearGraphTags(file);
		expect(app.vault.process).not.toHaveBeenCalled();

		await service.clearAllTags();
		expect(Notice).toHaveBeenCalledWith('Graph tag prefix is empty.');
	});

	test('matches exact prefix boundary and preserves non-string and sibling tags', async () => {
		const file = { path: 'test.md' } as TFile;
		const stats = { score: 0.25 } as any;
		const store = wireVaultProcess(
			app,
			[
				'---',
				'tags:',
				"  - '#arete/retention/high'",
				'  - arete/retention',
				'  - arete/retention-notes',
				'  - 42',
				'  - null',
				'---',
			].join('\n'),
		);

		await service.updateGraphTags(file, stats);
		expect(app.vault.process).toHaveBeenCalledTimes(1);
		expect(store.getFrontmatter().tags).toEqual([
			'arete/retention-notes',
			42,
			null,
			'arete/retention/low',
		]);
	});

	test('skips vault.process when cached tags already have the exact target tag', async () => {
		const file = { path: 'test.md' } as TFile;
		(app.metadataCache.getFileCache as jest.Mock).mockReturnValue({
			frontmatter: { tags: ['topic', 'arete/retention/high'] },
		});

		const changed = await service.updateGraphTags(file, { score: 0.05 } as any);
		expect(changed).toBe(false);
		expect(app.vault.process).not.toHaveBeenCalled();
	});

	test('clearAllTags pre-filters files using metadataCache', async () => {
		const match = { path: 'match.md' } as TFile;
		const unrelated = { path: 'unrelated.md' } as TFile;
		(app.vault.getMarkdownFiles as jest.Mock).mockReturnValue([match, unrelated]);
		(app.metadataCache.getFileCache as jest.Mock).mockImplementation((f: TFile) =>
			f.path === 'match.md'
				? { frontmatter: { tags: ['arete/retention/low'] } }
				: { frontmatter: { tags: ['unrelated'] } },
		);
		service.clearGraphTags = jest.fn().mockResolvedValue(true);

		await service.clearAllTags();
		expect(service.clearGraphTags).toHaveBeenCalledTimes(1);
		expect(service.clearGraphTags).toHaveBeenCalledWith(match);
	});

	test('clearAllTags continues past broken YAML files and counts only modified files', async () => {
		const broken = { path: 'broken.md' } as TFile;
		const unchanged = { path: 'unchanged.md' } as TFile;
		const valid = { path: 'valid.md' } as TFile;
		(app.vault.getMarkdownFiles as jest.Mock).mockReturnValue([broken, unchanged, valid]);
		const contents: Record<string, string> = {
			'broken.md': '---\ncards: [\n---\n',
			'unchanged.md': '---\ntags: [other]\n---\n',
			'valid.md': '---\ntags:\n  - arete/retention/low\n  - keep\n---\n',
		};
		(app.vault.process as jest.Mock).mockImplementation(
			async (f: TFile, fn: (data: string) => string) => {
				contents[f.path] = fn(contents[f.path]);
				return contents[f.path];
			},
		);
		const errSpy = jest.spyOn(console, 'error').mockImplementation(() => undefined);
		try {
			await service.clearAllTags();
			expect(contents['valid.md']).not.toContain('arete/retention/low');
			expect(contents['valid.md']).toContain('keep');
			expect(Notice).toHaveBeenCalledWith(
				expect.stringContaining('Cleared tags from 1 files'),
			);
		} finally {
			errSpy.mockRestore();
		}
	});
});
