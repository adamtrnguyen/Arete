import * as path from 'path';
import { App, Notice } from 'obsidian';
import { spawn } from 'child_process';
import * as fs from 'fs';
import { createMockChildProcess, onLinux } from '../../test-setup';

onLinux();
import {
	isSyncLockHeld,
	LOG_KEEP_BYTES,
	LOG_MAX_BYTES,
	SYNC_LOCK_EXIT_CODE,
	SyncLog,
	SyncService,
} from '@infrastructure/arete/SyncService';
import { AretePluginSettings } from '@domain/settings';

// The shared setup mocks fs with sync functions only; the sync log uses fs.promises.
jest.mock('fs', () => ({
	appendFileSync: jest.fn(),
	readFileSync: jest.fn(),
	writeFileSync: jest.fn(),
	existsSync: jest.fn(),
	promises: {
		appendFile: jest.fn(),
		stat: jest.fn(),
		readFile: jest.fn(),
		writeFile: jest.fn(),
	},
}));
const fsp = fs.promises as unknown as Record<string, jest.Mock>;

/** Let pending promise callbacks (the log's async writes) run. */
const settle = () => new Promise((r) => setImmediate(r));

describe('SyncService', () => {
	let service: SyncService;
	let app: App;
	let settings: AretePluginSettings;
	let updateStatusBar: jest.Mock;

	beforeEach(() => {
		jest.clearAllMocks();
		app = new App();
		(app.vault.adapter as any).getBasePath = jest.fn().mockReturnValue('/mock/vault/path');

		settings = {
			python_path: 'python3',
			debug_mode: false,
			backend: 'auto',
			workers: 4,
			anki_connect_url: 'http://localhost:8765',
			anki_media_dir: '',
			renderer_mode: 'obsidian',
			stats_algorithm: 'sm2',
			stats_lapse_threshold: 3,
			stats_ease_threshold: 2100,
			stats_difficulty_threshold: 0.9,
			graph_coloring_enabled: false,
			graph_tag_prefix: 'arete/retention',
			sync_on_save: false,
			sync_on_save_delay: 2000,
			ui_expanded_decks: [],
			ui_expanded_concepts: [],
			last_sync_time: null,
			project_root: '',
		};

		updateStatusBar = jest.fn();
		fsp.appendFile.mockResolvedValue(undefined);
		fsp.writeFile.mockResolvedValue(undefined);
		fsp.stat.mockRejectedValue(Object.assign(new Error('ENOENT'), { code: 'ENOENT' }));

		service = new SyncService(app, settings, { dir: 'test-plugin-dir' });
	});

	const okReportJson = JSON.stringify({
		ok: true,
		generated: 1,
		changed: 1,
		errors: 0,
		message: null,
		prune: null,
	});

	test('runSync for a specific file passes --force without clearing the vault cache', async () => {
		const mockChild = createMockChildProcess();
		(spawn as jest.Mock).mockReturnValue(mockChild);

		const syncPromise = service.runSync(false, '/mock/path/file.md', true, updateStatusBar);
		mockChild.stdout.emit('data', Buffer.from(okReportJson));
		mockChild.emit('close', 0);
		await syncPromise;

		const argv = (spawn as jest.Mock).mock.calls[0][1] as string[];
		expect(spawn).toHaveBeenCalledWith(
			'python3',
			expect.arrayContaining([
				'sync',
				'--json',
				'--no-dry-run',
				'--no-prune',
				'--force',
				'--no-clear-cache',
				'--backend',
				'auto',
				'--anki-connect-url',
				'http://localhost:8765',
				'/mock/path/file.md',
			]),
			expect.any(Object),
		);
		expect(argv).not.toContain('--clear-cache');
		expect(updateStatusBar).toHaveBeenCalledWith('syncing');
		expect(updateStatusBar).toHaveBeenCalledWith('success');
	});

	test('runSync normal vault sync passes explicit --no-prune, --no-dry-run, --no-force, --no-clear-cache', async () => {
		const mockChild = createMockChildProcess();
		(spawn as jest.Mock).mockReturnValue(mockChild);

		const syncPromise = service.runSync(false, null, false, updateStatusBar);
		mockChild.stdout.emit('data', Buffer.from(okReportJson));
		mockChild.emit('close', 0);
		await syncPromise;

		const argv = (spawn as jest.Mock).mock.calls[0][1] as string[];
		expect(argv).toEqual(
			expect.arrayContaining([
				'sync',
				'--json',
				'--no-dry-run',
				'--no-prune',
				'--no-force',
				'--no-clear-cache',
				'--backend',
				'auto',
				'--anki-connect-url',
				'http://localhost:8765',
			]),
		);
		expect(argv).not.toContain('--prune');
		expect(argv).not.toContain('--force');
		expect(argv).not.toContain('--clear-cache');
	});

	test('runSync with all flags and custom settings', async () => {
		service.settings.anki_connect_url = 'http://anki:8765';
		service.settings.anki_media_dir = '/anki/media';
		service.settings.backend = 'direct';
		const mockChild = createMockChildProcess();
		(spawn as jest.Mock).mockReturnValue(mockChild);

		const syncPromise = service.runSync(true, null, true, updateStatusBar);
		mockChild.stdout.emit('data', Buffer.from(okReportJson));
		mockChild.emit('close', 0);
		await syncPromise;

		expect(spawn).toHaveBeenCalledWith(
			'python3',
			expect.arrayContaining([
				'--no-dry-run',
				'--prune',
				'--force',
				'--clear-cache',
				'--backend',
				'direct',
				'--anki-connect-url',
				'http://anki:8765',
				'--anki-media-dir',
				'/anki/media',
			]),
			expect.any(Object),
		);
	});

	test('dispose kills a sync in flight; the stopped sync shows no notice', async () => {
		const mockChild = createMockChildProcess();
		(spawn as jest.Mock).mockReturnValue(mockChild);

		const syncPromise = service.runSync(false, null, false, updateStatusBar);
		(Notice as unknown as jest.Mock).mockClear();
		updateStatusBar.mockClear();
		service.dispose();
		mockChild.emit('close', null, 'SIGTERM');
		await syncPromise;

		expect(mockChild.kill).toHaveBeenCalledTimes(1);
		expect(Notice).not.toHaveBeenCalled();
		expect(updateStatusBar).not.toHaveBeenCalled();
	});

	test('runSync resolves once the process has exited, with how it ended', async () => {
		const mockChild = createMockChildProcess();
		(spawn as jest.Mock).mockReturnValue(mockChild);
		let outcome: string | undefined;

		const run = service.runSync(false, null, false, updateStatusBar).then((o) => (outcome = o));
		await settle();
		expect(outcome).toBeUndefined();
		mockChild.stdout.emit('data', Buffer.from(okReportJson));
		mockChild.emit('close', 0);
		await run;

		expect(outcome).toBe('success');
	});

	test('a sync stopped by dispose shows nothing, also when uv exits with a code', async () => {
		const mockChild = createMockChildProcess();
		(spawn as jest.Mock).mockReturnValue(mockChild);
		const run = service.runSync(false, null, false, updateStatusBar);
		(Notice as unknown as jest.Mock).mockClear();
		updateStatusBar.mockClear();

		service.dispose();
		mockChild.emit('close', 143, null);

		expect(await run).toBe('stopped');
		expect(Notice).not.toHaveBeenCalled();
		expect(updateStatusBar).not.toHaveBeenCalled();
	});

	test('a sync killed by timeout reports failure and resets status bar to error', async () => {
		jest.useFakeTimers();
		const errSpy = jest.spyOn(console, 'error').mockImplementation(() => undefined);
		try {
			const mockChild = createMockChildProcess();
			(spawn as jest.Mock).mockReturnValue(mockChild);
			const run = service.runSync(false, null, false, updateStatusBar);

			jest.advanceTimersByTime(10 * 60_000);
			expect(mockChild.kill).toHaveBeenCalledTimes(1);
			mockChild.emit('close', null, 'SIGTERM');

			expect(await run).toBe('failed');
			expect(updateStatusBar).toHaveBeenCalledWith('error', 'Sync timed out');
			expect(Notice).toHaveBeenLastCalledWith(
				'Sync timed out, check that Anki is responsive and see the log.',
			);
			expect(errSpy).toHaveBeenCalledWith('[Arete] Sync timed out', '');
		} finally {
			errSpy.mockRestore();
			jest.useRealTimers();
		}
	});

	test('a sync stopped by an external signal without dispose reports failure', async () => {
		const errSpy = jest.spyOn(console, 'error').mockImplementation(() => undefined);
		try {
			const mockChild = createMockChildProcess();
			(spawn as jest.Mock).mockReturnValue(mockChild);
			const run = service.runSync(false, null, false, updateStatusBar);

			mockChild.emit('close', null, 'SIGTERM');

			expect(await run).toBe('failed');
			expect(updateStatusBar).toHaveBeenCalledWith('error', 'Stopped (SIGTERM)');
			expect(Notice).toHaveBeenLastCalledWith('Sync was stopped (SIGTERM), see the log.');
			expect(errSpy).toHaveBeenCalledWith('[Arete] Sync was stopped (SIGTERM)', '');
		} finally {
			errSpy.mockRestore();
		}
	});

	describe('the JSON report and prune', () => {
		const report = (prune: unknown = null, over: Record<string, unknown> = {}) =>
			JSON.stringify({
				ok: true,
				generated: 3,
				changed: 2,
				errors: 0,
				message: null,
				prune,
				...over,
			});
		const preview = {
			status: 'unconfirmed',
			plan_digest: 'a'.repeat(64),
			message: 'Prune not confirmed, so nothing was deleted.',
			notes: [{ nid: 7, arete_id: 'arete_X', deck: 'Old' }],
			decks: ['Old'],
			note_count: 1,
			deck_count: 1,
		};
		const deleted = { ...preview, status: 'deleted', message: 'Deleted 1 notes and 1 decks.' };

		/** Each spawn prints the next stdout and exits with the next code. */
		function scriptedRuns(...runs: [string, number][]) {
			(spawn as jest.Mock).mockImplementation(() => {
				const child = createMockChildProcess();
				const [stdout, code] = runs.shift()!;
				setImmediate(() => {
					child.stdout.emit('data', Buffer.from(stdout));
					child.emit('close', code);
				});
				return child;
			});
		}
		const argvs = () => (spawn as jest.Mock).mock.calls.map((c) => c[1] as string[]);
		const notices = () => (Notice as unknown as jest.Mock).mock.calls.map((c) => c[0]);
		const lastNotice = () => notices()[notices().length - 1];

		test('every sync asks for --json and reports cards changed from it', async () => {
			scriptedRuns([report(), 0]);
			expect(await service.runSync(false, null, false, updateStatusBar)).toBe('success');
			expect(argvs()[0]).toEqual(expect.arrayContaining(['sync', '--json']));
			expect(notices()).toContain('Sync completed, 2 cards changed in Anki.');
		});

		test('prune runs without --confirm-plan, shows the preview, and deletes only after a yes', async () => {
			scriptedRuns([report(preview), 0], [report(deleted, { changed: 0 }), 0]);
			const confirm = jest.fn().mockResolvedValue(true);

			const outcome = await service.runSync(true, null, false, updateStatusBar, confirm);

			expect(outcome).toBe('success');
			expect(confirm).toHaveBeenCalledWith(expect.objectContaining({ note_count: 1 }));
			expect(argvs()).toHaveLength(2);
			expect(argvs()[0]).toContain('--prune');
			expect(argvs()[0]).not.toContain('--confirm-plan');
			expect(argvs()[1]).toEqual(
				expect.arrayContaining(['--prune', '--confirm-plan', 'a'.repeat(64), '--json']),
			);
			expect(lastNotice()).toBe(
				'Sync completed, Anki was already up to date. Deleted 1 note and 1 deck from Anki.',
			);
		});

		test('an old CLI cannot authorize an unbound second run', async () => {
			scriptedRuns([report({ ...preview, plan_digest: undefined }), 0]);
			const confirm = jest.fn().mockResolvedValue(true);
			expect(await service.runSync(true, null, false, updateStatusBar, confirm)).toBe(
				'failed',
			);
			expect(argvs()).toHaveLength(1);
			expect(confirm).not.toHaveBeenCalled();
		});

		test('cancelling the preview deletes nothing and says so', async () => {
			scriptedRuns([report(preview), 0]);
			const confirm = jest.fn().mockResolvedValue(false);

			await service.runSync(true, null, false, updateStatusBar, confirm);

			expect(argvs()).toHaveLength(1);
			expect(lastNotice()).toBe('Prune cancelled, nothing was deleted.');
		});

		test('without a way to ask, prune deletes nothing', async () => {
			scriptedRuns([report(preview), 0]);
			await service.runSync(true, null, false, updateStatusBar);
			expect(argvs()).toHaveLength(1);
			expect(argvs()[0]).not.toContain('--confirm-plan');
		});

		test('nothing to prune asks nothing and says so', async () => {
			scriptedRuns([report({ ...preview, status: 'clean', notes: [], decks: [] }), 0]);
			const confirm = jest.fn();
			await service.runSync(true, null, false, updateStatusBar, confirm);
			expect(confirm).not.toHaveBeenCalled();
			expect(lastNotice()).toBe('Sync completed, 2 cards changed in Anki. Nothing to prune.');
		});

		test('a sync that failed is not offered for deletion', async () => {
			scriptedRuns([report(preview, { ok: false, errors: 2, message: '2 errors' }), 1]);
			const confirm = jest.fn();
			expect(await service.runSync(true, null, false, updateStatusBar, confirm)).toBe(
				'failed',
			);
			expect(confirm).not.toHaveBeenCalled();
			expect(lastNotice()).toMatch(/Nothing was deleted, because the sync did not complete/);
		});

		test('a prune status the plugin does not know is shown as not deleted', async () => {
			const odd = { ...preview, status: 'held_back', message: 'Some cards failed.' };
			scriptedRuns([report(odd), 0]);
			await service.runSync(true, null, false, updateStatusBar, jest.fn());
			expect(lastNotice()).toMatch(/Nothing was deleted\. Some cards failed\.$/);
		});

		test('stdout that is not JSON fails cleanly even on exit 0', async () => {
			const errSpy = jest.spyOn(console, 'error').mockImplementation(() => undefined);
			scriptedRuns(['INFO: done', 0]);
			expect(await service.runSync(false, null, false, updateStatusBar)).toBe('failed');
			expect(updateStatusBar).toHaveBeenCalledWith('error');
			expect(notices()).toContain('Sync did not return a valid report, see the log.');
			expect(errSpy).toHaveBeenCalledWith(
				expect.stringContaining('[Arete] Sync exited with code 0 without a JSON report'),
				expect.any(String),
			);
			errSpy.mockRestore();
		});
	});

	describe('another sync holds the lock', () => {
		test('the lock exit is reported as a running sync, not as a failure', async () => {
			const mockChild = createMockChildProcess();
			(spawn as jest.Mock).mockReturnValue(mockChild);
			const run = service.runSync(false, null, false, updateStatusBar);

			mockChild.stderr.emit(
				'data',
				'Another Arete sync is running, so this sync did nothing. Run it again after. ' +
					'(lock: /Users/u/.config/arete/cache.db.lock)\n',
			);
			mockChild.emit('close', SYNC_LOCK_EXIT_CODE);

			expect(await run).toBe('busy');
			expect(Notice).toHaveBeenLastCalledWith('A sync is already running.');
			expect(updateStatusBar).not.toHaveBeenCalledWith('error');
			expect(updateStatusBar).toHaveBeenLastCalledWith('idle');
		});

		test('isSyncLockHeld needs both the exit code and the message', () => {
			expect(
				isSyncLockHeld(75, 'Another Arete sync is running, so this sync did nothing.'),
			).toBe(true);
			expect(isSyncLockHeld(75, 'something else')).toBe(false);
			expect(isSyncLockHeld(1, 'Another Arete sync is running')).toBe(false);
		});
	});

	describe('runSync - error cases', () => {
		beforeEach(() => {
			jest.spyOn(console, 'error').mockImplementation(() => {
				/* ignore console errors in tests */
			});
		});

		afterEach(() => {
			(console.error as jest.Mock).mockRestore();
		});

		test('spawn error', async () => {
			const mockChild = createMockChildProcess();
			(spawn as jest.Mock).mockReturnValue(mockChild);

			const syncPromise = service.runSync(false, null, false, updateStatusBar);

			mockChild.emit('error', new Error('Failed to start'));
			await syncPromise;

			expect(updateStatusBar).toHaveBeenCalledWith('error', 'Failed to start');
		});

		/** Run a sync whose process prints `stdout`/`stderr` and exits with `code`. */
		async function failing(stderr: string, code = 1, stdout = '') {
			const mockChild = createMockChildProcess();
			(spawn as jest.Mock).mockReturnValue(mockChild);
			const run = service.runSync(false, null, false, updateStatusBar);
			if (stdout) mockChild.stdout.emit('data', stdout);
			mockChild.stderr.emit('data', stderr);
			mockChild.emit('close', code);
			return run;
		}
		const lastNotice = () => {
			const calls = (Notice as unknown as jest.Mock).mock.calls;
			return calls[calls.length - 1][0];
		};
		const stopped = (message: string) =>
			JSON.stringify({
				ok: false,
				generated: 0,
				changed: 0,
				errors: 0,
				message,
				prune: null,
			});

		test('a refused connection says Anki is not reachable', async () => {
			expect(await failing('httpx.ConnectError: [Errno 61] Connection refused')).toBe(
				'failed',
			);
			expect(updateStatusBar).toHaveBeenCalledWith('error');
			expect(lastNotice()).toMatch(/^Anki is not reachable/);
		});

		test('an outdated add-on says to update it and restart Anki, not that Anki is unreachable', async () => {
			const msg =
				"The Anki add-on lacks the 'getHomeDecks' action the sync needs. Update the " +
				'arete_ankiconnect add-on and restart Anki.';
			await failing(
				`ERROR: AnkiConnect call failed: unsupported action\n${msg}`,
				1,
				stopped(msg),
			);
			expect(lastNotice()).toBe(
				'The Anki add-on is out of date, update arete_ankiconnect and restart Anki.',
			);
			expect(console.error).toHaveBeenCalledWith(
				'[Arete] Sync failed',
				msg,
				expect.stringContaining('unsupported action'),
			);

			(Notice as unknown as jest.Mock).mockClear();
			await failing('ERROR: AnkiConnect call failed: unsupported action');
			expect(lastNotice()).toMatch(/^The Anki add-on is out of date/);
		});

		test('Arete missing from the Python environment points to the Python setting', async () => {
			await failing("ModuleNotFoundError: No module named 'arete'");
			expect(lastNotice()).toBe(
				'Arete is not installed for this Python, check the Python executable setting.',
			);
		});

		test('a Python that cannot be started points to the Python setting', async () => {
			const mockChild = createMockChildProcess();
			(spawn as jest.Mock).mockReturnValue(mockChild);
			const run = service.runSync(false, null, false, updateStatusBar);
			mockChild.emit(
				'error',
				Object.assign(new Error('spawn python3 ENOENT'), { code: 'ENOENT' }),
			);
			expect(await run).toBe('failed');
			expect(lastNotice()).toBe(
				'Python or Arete was not found, check the Python executable setting.',
			);
		});

		test('an unknown early stop shows the first line of its message, never a traceback', async () => {
			const msg = 'database is locked\nTraceback (most recent call last):\n  File "x.py"';
			await failing('', 1, stopped(msg));
			expect(lastNotice()).toBe('Sync failed: database is locked');
			expect(console.error).toHaveBeenCalledWith('[Arete] Sync failed', msg, '');
		});

		test('general sync failure with log instruction', async () => {
			const mockChild = createMockChildProcess();
			(spawn as jest.Mock).mockReturnValue(mockChild);

			const syncPromise = service.runSync(false, null, false, updateStatusBar);

			mockChild.stderr.emit('data', 'Unknown error occurred');
			mockChild.emit('close', 1);
			await syncPromise;

			expect(updateStatusBar).toHaveBeenCalledWith('error');
			expect(Notice).toHaveBeenCalledWith(
				expect.stringContaining('Sync failed with exit code'),
			);
		});

		test('handles stdout data logging', async () => {
			const mockChild = createMockChildProcess();
			(spawn as jest.Mock).mockReturnValue(mockChild);
			const syncPromise = service.runSync(false, null, false, updateStatusBar);

			mockChild.stdout.emit('data', Buffer.from('Syncing note 1\nSyncing note 2'));
			mockChild.emit('close', 0);
			await syncPromise;
			// Coverage for stdout handler (implicitly through execution)
		});

		test('missing vault path (getBasePath undefined)', async () => {
			(app.vault.adapter as any).getBasePath = undefined;
			await service.runSync(false, null, false, updateStatusBar);
			expect(updateStatusBar).toHaveBeenCalledWith('error', 'No Vault Path');
		});

		test('exception during spawn catch block', async () => {
			(spawn as jest.Mock).mockImplementation(() => {
				throw new Error('Spawn failed immediately');
			});
			await service.runSync(false, null, false, updateStatusBar);
			expect(updateStatusBar).toHaveBeenCalledWith('error', 'Spawn failed immediately');
		});

		test('runSync with debug mode (verbose)', async () => {
			service.settings.debug_mode = true;
			const mockChild = createMockChildProcess();
			(spawn as jest.Mock).mockReturnValue(mockChild);

			const promise = service.runSync(false, null, false, updateStatusBar);
			mockChild.emit('close', 0);
			await promise;

			expect(spawn).toHaveBeenCalledWith(
				'python3',
				expect.arrayContaining(['--verbose']),
				expect.any(Object),
			);
		});

		test('log writes failure (catch block)', async () => {
			fsp.appendFile.mockRejectedValue(new Error('Disk full'));

			const mockChild = createMockChildProcess();
			(spawn as jest.Mock).mockReturnValue(mockChild);
			const promise = service.runSync(false, null, false, updateStatusBar);
			mockChild.emit('close', 0);
			await promise;
			await settle();

			expect(console.error).toHaveBeenCalledWith(
				expect.stringContaining('Failed to write to log file'),
				expect.any(Error),
			);
		});
	});

	describe('CLI sync log', () => {
		const logPath = path.join('/mock/vault/path', 'test-plugin-dir', 'arete_plugin.log');

		test('many output lines become one async append, never a sync write', async () => {
			jest.spyOn(console, 'log').mockImplementation(() => undefined);
			const errSpy = jest.spyOn(console, 'error').mockImplementation(() => undefined);
			const mockChild = createMockChildProcess();
			(spawn as jest.Mock).mockReturnValue(mockChild);
			const run = service.runSync(false, null, false, updateStatusBar);

			const lines = Array.from({ length: 500 }, (_, i) => `note ${i}`).join('\n');
			mockChild.stdout.emit('data', Buffer.from(lines));
			mockChild.emit('close', 0);
			await run;
			await settle();

			expect(fs.appendFileSync).not.toHaveBeenCalled();
			expect(fsp.appendFile).toHaveBeenCalledTimes(1);
			const [pathArg, chunk] = fsp.appendFile.mock.calls[0];
			expect(pathArg).toBe(logPath);
			expect(chunk).toContain('STDOUT: note 0\n');
			expect(chunk).toContain('STDOUT: note 499\n');
			errSpy.mockRestore();
		});

		test('the tail of a failed run is on disk once the process closes', async () => {
			const mockChild = createMockChildProcess();
			(spawn as jest.Mock).mockReturnValue(mockChild);
			jest.spyOn(console, 'error').mockImplementation(() => undefined);
			const run = service.runSync(false, null, false, updateStatusBar);

			mockChild.stderr.emit('data', 'Traceback: boom');
			mockChild.emit('close', 1);
			await run;
			await settle();

			const written = fsp.appendFile.mock.calls.map((c) => c[1]).join('');
			expect(written).toContain('STDERR: Traceback: boom');
			expect(written).toContain('Process exited with code 1');
		});

		test('a spawn error is written too', async () => {
			const mockChild = createMockChildProcess();
			(spawn as jest.Mock).mockReturnValue(mockChild);
			const run = service.runSync(false, null, false, updateStatusBar);

			mockChild.emit('error', new Error('ENOENT python3'));
			await run;
			await settle();

			const written = fsp.appendFile.mock.calls.map((c) => c[1]).join('');
			expect(written).toContain('Process Error: ENOENT python3');
		});

		test('an oversized log is cut to its tail, at a line start, before the run appends', async () => {
			const lineCount = Math.ceil(LOG_MAX_BYTES / 20) + 1;
			const old = Buffer.from(
				Array.from({ length: lineCount }, (_, i) => `old line ${i}`.padEnd(19) + '\n').join(
					'',
				),
			);
			fsp.stat.mockResolvedValue({ size: old.length });
			fsp.readFile.mockResolvedValue(old);

			const log = new SyncLog(logPath);
			log.write('new run');
			await log.flush();

			const kept: Buffer = fsp.writeFile.mock.calls[0][1];
			expect(kept.length).toBeLessThanOrEqual(LOG_KEEP_BYTES);
			expect(kept.length).toBeGreaterThan(LOG_KEEP_BYTES - 20);
			expect(kept.toString()).toMatch(/^old line \d+ +\n/);
			expect(kept.toString().endsWith(`old line ${lineCount - 1}`.padEnd(19) + '\n')).toBe(
				true,
			);
			expect(fsp.writeFile.mock.invocationCallOrder[0]).toBeLessThan(
				fsp.appendFile.mock.invocationCallOrder[0],
			);
		});

		test('a log under the limit is left alone', async () => {
			fsp.stat.mockResolvedValue({ size: 10 });
			const log = new SyncLog(logPath);
			log.write('line');
			await log.flush();
			expect(fsp.readFile).not.toHaveBeenCalled();
			expect(fsp.writeFile).not.toHaveBeenCalled();
		});
	});
});
