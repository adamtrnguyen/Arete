import { App, Notice } from 'obsidian';
import { promises as fsp } from 'fs';
import * as path from 'path';
import { AretePluginSettings } from '@domain/settings';
import {
	AreteProcesses,
	PythonCommand,
	resolvePythonCommand,
	vaultBasePath,
} from '@infrastructure/arete/PythonProcess';
import { debugLog } from '@domain/debugLog';
import {
	failureSummary,
	knownFailure,
	parseSyncReport,
	pendingPrune,
	PruneReport,
	pruneSummary,
	SyncReport,
	syncSummary,
} from '@domain/syncReport';

/** A log larger than this is cut to its last LOG_KEEP_BYTES when a run starts. */
export const LOG_MAX_BYTES = 1024 * 1024;
export const LOG_KEEP_BYTES = 256 * 1024;
const LOG_FLUSH_MS = 250;

/**
 * The CLI sync log (`arete_plugin.log`), written off the UI thread. Lines are buffered
 * and appended in order at most every LOG_FLUSH_MS; `flush()` writes the rest and
 * resolves once it is on disk. A run first bounds the file's size.
 */
export class SyncLog {
	private buffer: string[] = [];
	private timer: number | null = null;
	private writing: Promise<void>;

	constructor(private logPath: string) {
		this.writing = logPath ? this.bound() : Promise.resolve();
	}

	write(msg: string): void {
		this.buffer.push(`[${new Date().toISOString()}] ${msg}\n`);
		if (!this.timer) this.timer = window.setTimeout(() => void this.flush(), LOG_FLUSH_MS);
	}

	flush(): Promise<void> {
		if (this.timer) window.clearTimeout(this.timer);
		this.timer = null;
		if (!this.logPath || this.buffer.length === 0) return this.writing;
		const chunk = this.buffer.join('');
		this.buffer = [];
		this.writing = this.writing
			.then(() => fsp.appendFile(this.logPath, chunk))
			.catch((e) => console.error('[Arete] Failed to write to log file', e));
		return this.writing;
	}

	/** Cut an oversized log to its last LOG_KEEP_BYTES, starting at a line boundary. */
	private async bound(): Promise<void> {
		try {
			const { size } = await fsp.stat(this.logPath);
			if (size <= LOG_MAX_BYTES) return;
			const content = await fsp.readFile(this.logPath);
			const tail = content.subarray(content.length - LOG_KEEP_BYTES);
			const lineStart = tail.indexOf(10) + 1; // after the first newline
			await fsp.writeFile(this.logPath, tail.subarray(lineStart));
		} catch {
			// No log yet, or unreadable: appends report their own failures.
		}
	}
}

/** The exit code `arete sync` uses when another sync holds the sync lock. */
export const SYNC_LOCK_EXIT_CODE = 75;
/** The text of the line `arete sync` prints on stderr when another sync holds the lock. */
const SYNC_LOCK_PATTERN = /another arete sync is running/i;

/** Whether a sync stopped because another sync, in any process, was running. */
export function isSyncLockHeld(code: number | null, stderr: string): boolean {
	return code === SYNC_LOCK_EXIT_CODE && SYNC_LOCK_PATTERN.test(stderr);
}

export type SyncStatus = 'idle' | 'syncing' | 'error' | 'success';

/** How a sync ended: it ran, it failed, another sync held the lock, or the plugin stopped it. */
export type SyncOutcome = 'success' | 'failed' | 'busy' | 'stopped';

/** Shows the user a prune preview; resolves true when they confirm the deletion. */
export type ConfirmPrune = (preview: PruneReport) => Promise<boolean>;

/**
 * What one `arete` process left behind. `spawnError` is set when it never started;
 * `report` is the JSON it printed, null when stdout held none.
 */
interface ProcessResult {
	code: number | null;
	signal: NodeJS.Signals | null;
	timedOut?: boolean;
	stderr: string;
	report: SyncReport | null;
	spawnError?: Error;
}

/** Generous timeout for a full-vault sync (10 minutes). */
const SYNC_TIMEOUT_MS = 10 * 60_000;

export class SyncService {
	app: App;
	settings: AretePluginSettings;
	pluginManifest: any;

	private processes: AreteProcesses;
	private disposed = false;

	constructor(app: App, settings: AretePluginSettings, manifest: any) {
		this.app = app;
		this.settings = settings;
		this.pluginManifest = manifest;
		this.processes = new AreteProcesses(vaultBasePath(app), SYNC_TIMEOUT_MS);
	}

	/**
	 * Kill a sync in flight and refuse new ones. For plugin unload. A sync cut short
	 * leaves Anki partly updated; the next sync completes it (Obsidian is the source).
	 */
	dispose(): void {
		this.disposed = true;
		this.processes.killAll();
	}

	/**
	 * Run `arete sync` on the vault or on one file, and resolve once it has exited.
	 * Progress goes to the log and the status bar; the result goes to a notice.
	 *
	 * Prune runs without a confirmation digest first, so the CLI deletes nothing and returns a preview.
	 * When the preview lists notes or decks, `confirmPrune` shows it, and only a yes runs
	 * `sync --prune --confirm-plan`. With no `confirmPrune`, nothing is deleted.
	 */
	async runSync(
		prune = false,
		targetPath: string | null = null,
		force = false,
		updateStatusBar: (state: SyncStatus, msg?: string) => void,
		confirmPrune?: ConfirmPrune,
	): Promise<SyncOutcome> {
		updateStatusBar('syncing');
		new Notice(targetPath ? 'Syncing file...' : 'Starting sync...');

		const vaultPath = vaultBasePath(this.app);
		if (!vaultPath) {
			new Notice('Cannot determine the vault path.');
			updateStatusBar('error', 'No Vault Path');
			return 'failed';
		}

		const pluginDir =
			(this.pluginManifest && this.pluginManifest.dir) ||
			`${this.app.vault.configDir}/plugins/arete`;
		const syncLog = new SyncLog(path.join(vaultPath, pluginDir, 'arete_plugin.log'));
		const log = (msg: string) => {
			debugLog(`[Arete] ${msg.trim()}`);
			syncLog.write(msg);
		};

		log(`\n\n=== STARTING NEW SYNC RUN ===`);
		log(`Vault: ${vaultPath}`);

		const resolved = resolvePythonCommand(this.settings, vaultPath);
		const run = (digest?: string) => {
			const target = targetPath || vaultPath;
			const args = [
				...resolved.args,
				...this.syncArgs(prune, force, digest, targetPath),
				target,
			];
			log(`Spawning: ${resolved.cmd} ${args.join(' ')}`);
			return this.runProcess(resolved, args, log);
		};

		let result = await run();
		const preview = result.code === 0 ? pendingPrune(result.report) : null;
		if (preview && !this.disposed) {
			const confirmed = await this.confirmPrunePreview(
				preview,
				result.report!,
				log,
				syncLog,
				updateStatusBar,
				confirmPrune,
			);
			if (confirmed.outcome !== null) return confirmed.outcome;
			updateStatusBar('syncing');
			new Notice('Deleting from Anki...');
			result = await run(confirmed.digest);
		}
		void syncLog.flush();
		return this.report(result, updateStatusBar);
	}

	private async confirmPrunePreview(
		preview: NonNullable<ReturnType<typeof pendingPrune>>,
		firstReport: NonNullable<ProcessResult['report']>,
		log: (msg: string) => void,
		syncLog: SyncLog,
		updateStatusBar: (state: SyncStatus, msg?: string) => void,
		confirmPrune?: ConfirmPrune,
	): Promise<{ outcome: SyncOutcome | null; digest?: string }> {
		void syncLog.flush();
		new Notice(syncSummary(firstReport));
		const digest = preview.plan_digest;
		if (!digest || !/^[a-f0-9]{64}$/.test(digest)) {
			new Notice('Update the Arete CLI to confirm this prune safely.');
			updateStatusBar('error');
			return { outcome: 'failed' };
		}
		const confirmed = confirmPrune ? await confirmPrune(preview) : false;
		if (this.disposed) return { outcome: 'stopped' };
		if (!confirmed) {
			log('Prune cancelled: nothing was deleted.');
			void syncLog.flush();
			new Notice('Prune cancelled, nothing was deleted.');
			updateStatusBar('success');
			return { outcome: 'success' };
		}
		return { outcome: null, digest };
	}

	/** The options after `sync`, from the command and the settings. */
	private syncArgs(
		prune: boolean,
		force: boolean,
		digest: string | undefined,
		targetPath: string | null,
	): string[] {
		const args: string[] = [];
		if (this.settings.debug_mode) args.push('--verbose');
		args.push('sync', '--json', '--no-dry-run');
		if (prune) {
			args.push('--prune');
			if (digest) args.push('--confirm-plan', digest);
		} else {
			args.push('--no-prune');
		}
		// Only a full-vault force sync clears the whole cache; single-file force bypasses it via --force.
		if (force) {
			args.push('--force', targetPath ? '--no-clear-cache' : '--clear-cache');
		} else {
			args.push('--no-force', '--no-clear-cache');
		}
		if (this.settings.backend) {
			args.push('--backend', this.settings.backend);
		}
		if (this.settings.workers) args.push('--workers', this.settings.workers.toString());
		if (this.settings.anki_connect_url) {
			args.push('--anki-connect-url', this.settings.anki_connect_url);
		}
		if (this.settings.anki_media_dir) {
			args.push('--anki-media-dir', this.settings.anki_media_dir);
		}
		return args;
	}

	/** Start one `arete` process and resolve once it has exited or failed to start. */
	private async runProcess(
		resolved: PythonCommand,
		args: string[],
		log: (msg: string) => void,
	): Promise<ProcessResult> {
		const res = await this.processes.exec(resolved, args, {
			env: resolved.env,
			onStdout: (str) => {
				for (const l of str.split('\n')) if (l) log(`STDOUT: ${l}`);
			},
			onStderr: (str) => {
				for (const l of str.split('\n')) if (l) log(`STDERR: ${l}`);
			},
		});
		if (res.spawnError) {
			log(`Process Error: ${res.spawnError.message}`);
			return {
				code: null,
				signal: null,
				stderr: res.stderr,
				report: null,
				spawnError: res.spawnError,
			};
		}
		log(
			res.timedOut
				? `Process timed out (${res.signal ?? res.code})`
				: res.signal
					? `Process stopped (${res.signal})`
					: `Process exited with code ${res.code}`,
		);
		return {
			code: res.code,
			signal: res.signal,
			timedOut: res.timedOut,
			stderr: res.stderr,
			report: parseSyncReport(res.stdout),
		};
	}

	private reportProcessFailure(
		result: ProcessResult,
		updateStatusBar: (state: SyncStatus, msg?: string) => void,
	): SyncOutcome | null {
		if (result.timedOut) {
			console.error('[Arete] Sync timed out', result.stderr);
			new Notice('Sync timed out, check that Anki is responsive and see the log.');
			updateStatusBar('error', 'Sync timed out');
			return 'failed';
		}
		if (result.signal) {
			console.error(`[Arete] Sync was stopped (${result.signal})`, result.stderr);
			new Notice(`Sync was stopped (${result.signal}), see the log.`);
			updateStatusBar('error', `Stopped (${result.signal})`);
			return 'failed';
		}
		if (result.spawnError) {
			const err = result.spawnError as NodeJS.ErrnoException;
			console.error('[Arete] Sync could not start', err);
			new Notice(
				err.code === 'ENOENT'
					? 'Python or Arete was not found, check the Python executable setting.'
					: `Failed to start sync: ${err.message}`,
			);
			updateStatusBar('error', err.message);
			return 'failed';
		}
		if (isSyncLockHeld(result.code, result.stderr)) {
			new Notice('A sync is already running.');
			updateStatusBar('idle');
			return 'busy';
		}
		return null;
	}

	/** Tell the user how the sync ended. */
	private report(
		result: ProcessResult,
		updateStatusBar: (state: SyncStatus, msg?: string) => void,
	): SyncOutcome {
		// Stopped by `dispose` on unload: the plugin that would show it is gone. `uv run`
		// passes the signal on and exits with a code, so the flag decides, not the signal.
		if (this.disposed) return 'stopped';

		const processOutcome = this.reportProcessFailure(result, updateStatusBar);
		if (processOutcome !== null) return processOutcome;

		const report = result.report;
		if (report) {
			// A failed sync's preview is never offered for confirmation.
			const unoffered = result.code !== 0 && report.prune?.status === 'unconfirmed';
			const prune = !report.prune
				? ''
				: unoffered
					? ' Nothing was deleted, because the sync did not complete.'
					: ` ${pruneSummary(report.prune)}`;
			if (result.code === 0) {
				new Notice(syncSummary(report) + prune);
				updateStatusBar('success');
				return 'success';
			}
			console.error('[Arete] Sync failed', report.message ?? '', result.stderr);
			new Notice(failureSummary(report, result.stderr) + prune);
			updateStatusBar('error');
			return 'failed';
		}

		// No valid JSON report on stdout (unexpected output or CLI crash).
		console.error(
			`[Arete] Sync exited with code ${result.code} without a JSON report`,
			result.stderr,
		);
		updateStatusBar('error');
		new Notice(
			knownFailure(result.stderr) ??
				(result.code === 0
					? 'Sync did not return a valid report, see the log.'
					: `Sync failed with exit code ${result.code}, see the log.`),
		);
		return 'failed';
	}
}
