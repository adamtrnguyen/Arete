import { App, Notice, requestUrl } from 'obsidian';
import { AretePluginSettings } from '@domain/settings';
import {
	AreteProcesses,
	parseJsonStdout,
	resolvePythonCommand,
	vaultBasePath,
} from '@infrastructure/arete/PythonProcess';
import { FileChecker } from '@/domain/ports';

export class CheckService implements FileChecker {
	app: App;
	settings: AretePluginSettings;

	private processes: AreteProcesses;

	constructor(app: App, settings: AretePluginSettings) {
		this.app = app;
		this.settings = settings;
		this.processes = new AreteProcesses(vaultBasePath(app));
	}

	/** Kill the checks and fixes in flight and refuse new ones. For plugin unload. */
	dispose(): void {
		this.processes.killAll();
	}

	async getCheckResult(filePath: string): Promise<any> {
		const resolved = resolvePythonCommand(this.settings, vaultBasePath(this.app) || undefined);
		const args = [...resolved.args, 'vault', 'check', '--json', '--', filePath];
		const res = await this.processes.exec(resolved, args);

		if (res.spawnError) throw res.spawnError;
		if (res.timedOut) throw new Error('arete vault check timed out.');
		if (res.signal) throw new Error(`arete vault check was stopped (${res.signal}).`);

		// `vault check --json` prints its JSON on a failed check too, so any exit code
		// with JSON on stdout is a result.
		try {
			return parseJsonStdout(res.stdout, 'arete vault check');
		} catch (e) {
			console.error('[Arete] Check stderr:', res.stderr);
			throw e instanceof Error ? e : new Error(String(e));
		}
	}

	async runFix(filePath: string): Promise<void> {
		const resolved = resolvePythonCommand(this.settings, vaultBasePath(this.app) || undefined);
		const res = await this.processes.exec(resolved, [
			...resolved.args,
			'vault',
			'fix',
			'--json',
			'--',
			filePath,
		]);

		if (res.spawnError) {
			console.error('[Arete] Fix failed:', res.spawnError);
			new Notice('Fix failed, check the developer console.');
			return;
		}
		if (res.timedOut) {
			console.error('[Arete] Fix timed out:', res.stderr || res.signal || `exit ${res.code}`);
			new Notice('Fix timed out, check the developer console.');
			return;
		}
		if (res.code === 0 && !res.signal) {
			try {
				const outcome = parseJsonStdout(res.stdout, 'arete vault fix');
				new Notice(outcome?.changed ? 'File auto-fixed.' : 'No fixable issues found.');
			} catch (e) {
				console.error('[Arete] Fix failed:', e);
				new Notice('Fix failed, check the developer console.');
			}
			return;
		}
		console.error('[Arete] Fix failed:', res.stderr || res.signal || `exit ${res.code}`);
		new Notice('Fix failed, check the developer console.');
	}

	/**
	 * Start Arete as the settings say (`<python> -m arete --help`, or the `arete` command)
	 * and say whether it ran. No shell: the setting is split as every command is.
	 */
	async testConfig(): Promise<void> {
		new Notice('Testing configuration...');

		if (!this.settings.python_path) {
			new Notice('The Python executable setting is empty.');
			return;
		}

		const resolved = resolvePythonCommand(this.settings);
		const label = [resolved.cmd, ...resolved.args].join(' ');
		const res = await this.processes.exec(resolved, [...resolved.args, '--help']);

		if (res.spawnError) {
			console.error('[Arete] Test configuration failed:', res.spawnError);
			new Notice(
				res.spawnError.code === 'ENOENT'
					? `Command failed: ${resolved.cmd} was not found.`
					: `Command failed: ${res.spawnError.message}`,
			);
			return;
		}
		if (res.timedOut) {
			console.error(
				'[Arete] Test configuration timed out:',
				res.stderr || res.signal || `exit ${res.code}`,
			);
			new Notice('Command failed: timed out');
			return;
		}
		if (res.code === 0 && !res.signal) {
			new Notice(`Arete runs: ${label}`);
			return;
		}
		const reason = res.signal ? `stopped (${res.signal})` : `exit ${res.code}`;
		console.error('[Arete] Test configuration failed:', res.stderr || reason);
		new Notice(`Command failed: ${(res.stderr || reason).substring(0, 200)}`);
	}

	/** Ask AnkiConnect for its version and tell the user whether it answered. */
	async testAnkiConnect() {
		try {
			const payload: Record<string, unknown> = { action: 'version', version: 6 };
			const apiKey = (this.settings.anki_connect_api_key || '').trim();
			if (apiKey) payload.key = apiKey;
			const response = await requestUrl({
				url: this.settings.anki_connect_url,
				method: 'POST',
				body: JSON.stringify(payload),
				contentType: 'application/json',
			});
			if (response.json?.error) {
				new Notice(`AnkiConnect returned an error: ${response.json.error}`, 6000);
			} else if (response.json?.result) {
				new Notice(`AnkiConnect v${response.json.result} is connected.`, 3000);
			} else {
				new Notice('AnkiConnect responded, but its version is unknown.', 5000);
			}
		} catch (e) {
			console.error('[Arete] AnkiConnect test failed:', e);
			new Notice('Cannot connect to AnkiConnect, check that Anki is running.', 8000);
		}
	}
}
