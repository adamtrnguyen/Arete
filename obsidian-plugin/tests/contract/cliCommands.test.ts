// Every `arete` command line the plugin builds names a registered CLI command and only the
// options that command declares (rule B3). The commands are read from the Typer sources;
// the command lines come from the real client and services, with every optional flag on.
// tests/test-setup.ts mocks fs, so the real module is taken explicitly (rule Q3).
import * as path from 'path';
import { spawn } from 'child_process';
import { App } from 'obsidian';
import { createMockChildProcess } from '../test-setup';
import { DEFAULT_SETTINGS } from '@/domain/settings';
import { AreteClient } from '@infrastructure/arete/AreteClient';
import { CheckService } from '@infrastructure/arete/CheckService';
import { SyncService } from '@infrastructure/arete/SyncService';
import { resolvePythonCommand } from '@infrastructure/arete/PythonProcess';

// SyncService's log writes through fs.promises, which the shared fs mock lacks.
jest.mock('fs', () => ({
	promises: {
		appendFile: jest.fn().mockResolvedValue(undefined),
		stat: jest.fn().mockRejectedValue(new Error('ENOENT')),
		readFile: jest.fn(),
		writeFile: jest.fn(),
	},
}));

const fs = jest.requireActual('fs') as typeof import('fs');
const iface = path.resolve(__dirname, '../../../src/arete/interface');

interface Command {
	options: Set<string>;
	/** Options that take no value. */
	flags: Set<string>;
	args: number;
}

interface Cli {
	root: Command;
	commands: Map<string, Command>; // 'sync', 'anki stats', ...
}

/** Read reusable `Name = Annotated[...]` option aliases from `_options.py`. */
function readOptionAliases(): Map<string, string> {
	const optionsPath = path.join(iface, '_options.py');
	const aliases = new Map<string, string>();
	if (!fs.existsSync(optionsPath)) return aliases;
	const src = fs.readFileSync(optionsPath, 'utf8');
	const defRe = /^(\w+)\s*=\s*(Annotated\[[\s\S]*?\n\])/gm;
	for (const m of src.matchAll(defRe)) {
		aliases.set(m[1], m[2]);
	}
	return aliases;
}

/** The parameters of a Typer function: one chunk per `    name: ...` parameter. */
function parseParams(block: string, aliases: Map<string, string>): Command {
	const cmd: Command = { options: new Set(), flags: new Set(), args: 0 };
	const chunks = block.split(/\n(?= {4}\w+:)/).filter((c) => /^\s*\w+:/.test(c));
	for (const rawChunk of chunks) {
		const name = rawChunk.trim().split(':')[0];
		let chunk = rawChunk;
		const aliasMatch = rawChunk.match(/^\s*\w+:\s*(\w+Option)\b/);
		if (aliasMatch && aliases.has(aliasMatch[1])) {
			chunk = rawChunk.replace(aliasMatch[1], aliases.get(aliasMatch[1])!);
		}
		if (/typer\.Context/.test(chunk)) continue;
		if (/typer\.Argument\(/.test(chunk)) {
			cmd.args++;
			continue;
		}
		const isBool = /^\s*\w+:\s*(?:Annotated\[\s*)?bool\b/.test(chunk);
		const isFlag = isBool || /count=True/.test(chunk);
		const declared = chunk.match(/typer\.Option\(\s*((?:"-[^"]*"\s*,\s*)*"-[^"]*")/);
		let names: string[];
		if (declared) {
			names = [...declared[1].matchAll(/"(-[^"]*)"/g)].flatMap((m) => m[1].split('/'));
		} else {
			const long = `--${name.replace(/_/g, '-')}`;
			names = isBool ? [long, `--no-${long.slice(2)}`] : [long];
		}
		for (const n of names) {
			cmd.options.add(n);
			if (isFlag) cmd.flags.add(n);
		}
	}
	return cmd;
}

/** The command tree the Typer apps register: `cli.py` and the `*_commands.py` modules it mounts. */
function readCli(): Cli {
	const aliases = readOptionAliases();
	const files = fs.readdirSync(iface).filter((f) => f === 'cli.py' || f.endsWith('_commands.py'));
	const sources = files.map((f) => fs.readFileSync(path.join(iface, f), 'utf8'));
	const all = sources.join('\n');

	// Typer variable -> the name it is mounted under at the root ('' for the root app).
	const mount = new Map<string, string>([['app', '']]);
	for (const m of all.matchAll(/app\.add_typer\(\s*(\w+)\s*,\s*name="([\w-]+)"/g)) {
		mount.set(m[1], m[2]);
	}

	const cli: Cli = {
		root: { options: new Set(), flags: new Set(), args: 0 },
		commands: new Map(),
	};
	// Every top-level function signature across cli.py and *_commands.py, for `app.command("x")(fn)`.
	const fnParams = new Map<string, string>();
	const fnRe = /^def (\w+)\(((?:[^)]|\)(?!(?:\s*->[^:\n]*)?:\s*\n))*)\)(?:\s*->[^:\n]*)?:\s*\n/gm;
	for (const m of all.matchAll(fnRe)) {
		fnParams.set(m[1], m[2]);
	}

	// Decorated commands & callbacks: `@group.command(...)` / `@app.callback(...)`.
	const decorated =
		/@(\w+)\.(command|callback)\(([^)]*)\)\s*\ndef (\w+)\(((?:[^)]|\)(?!(?:\s*->[^:\n]*)?:\s*\n))*)\)(?:\s*->[^:\n]*)?:\s*\n/g;
	for (const m of all.matchAll(decorated)) {
		const [, owner, kind, decoratorArgs, fn, params] = m;
		const group = mount.get(owner);
		if (group === undefined) continue;
		const parsed = parseParams(params, aliases);
		if (kind === 'callback') {
			if (group === '') cli.root = parsed;
			continue;
		}
		const explicit = decoratorArgs.match(/^\s*"([\w-]+)"/);
		const name = explicit ? explicit[1] : fn.replace(/_/g, '-');
		cli.commands.set(group ? `${group} ${name}` : name, parsed);
	}

	// Imperative registrations in cli.py: `app.command("sync")(sync)`.
	const imperative = /(\w+)\.command\(\s*"([\w-]+)"\s*\)\(\s*(\w+)\s*\)/g;
	for (const m of all.matchAll(imperative)) {
		const [, owner, name, fn] = m;
		const group = mount.get(owner);
		const params = fnParams.get(fn);
		if (group === undefined || params === undefined) continue;
		cli.commands.set(group ? `${group} ${name}` : name, parseParams(params, aliases));
	}
	return cli;
}

/** What is wrong with `argv` (the arguments after `arete`) against `cli`; empty when nothing. */
function check(cli: Cli, argv: string[]): string[] {
	const errors: string[] = [];
	let i = 0;
	while (i < argv.length && argv[i].startsWith('-')) {
		if (!cli.root.options.has(argv[i])) errors.push(`unknown global option ${argv[i]}`);
		i += cli.root.flags.has(argv[i]) ? 1 : 2;
	}
	let key = argv[i++];
	if (!cli.commands.has(key) && i < argv.length) key = `${key} ${argv[i++]}`;
	const cmd = cli.commands.get(key);
	if (!cmd) return [...errors, `no command "arete ${key}"`];

	let positional = 0;
	let endOfOptions = false;
	while (i < argv.length) {
		const tok = argv[i];
		if (!endOfOptions && tok === '--') {
			endOfOptions = true;
			i++;
			continue;
		}
		if (!endOfOptions && tok.startsWith('--')) {
			const eq = tok.indexOf('=');
			const opt = eq === -1 ? tok : tok.slice(0, eq);
			if (!cmd.options.has(opt)) errors.push(`"arete ${key}" has no option ${opt}`);
			i += eq !== -1 || cmd.flags.has(opt) ? 1 : 2;
		} else {
			positional++;
			i++;
		}
	}
	if (positional > cmd.args) {
		errors.push(`"arete ${key}" takes ${cmd.args} arguments, got ${positional}`);
	}
	return errors;
}

/** Every command line the plugin spawns, with every optional setting turned on. */
async function pluginCommandLines(): Promise<{
	lines: string[][];
	vaultRoots: (string | undefined)[];
	clientMethods: string[];
}> {
	const settings = {
		...DEFAULT_SETTINGS,
		python_path: 'python3',
		backend: 'ankiconnect' as const,
		anki_connect_url: 'http://anki:9999',
		anki_media_dir: '/media',
		workers: 4,
		debug_mode: true,
	};
	// A prune without --confirm-plan answers with a preview, so the confirmed run is spawned too.
	const preview = JSON.stringify({
		ok: true,
		prune: {
			status: 'unconfirmed',
			plan_digest: 'a'.repeat(64),
			notes: [],
			decks: ['Old'],
			note_count: 0,
			deck_count: 1,
		},
	});
	(spawn as jest.Mock).mockImplementation((_cmd: string, argv: string[]) => {
		const child = createMockChildProcess();
		const previewing = argv.includes('--prune') && !argv.includes('--confirm-plan');
		setImmediate(() => {
			child.stdout.emit('data', previewing ? preview : '{}');
			child.emit('close', 0);
		});
		return child;
	});

	const client = new AreteClient(settings, '/vault');
	const calls: Record<string, () => Promise<unknown>> = {
		getCardStats: () => client.getCardStats([1]),
		suspendCards: () => client.suspendCards([1]),
		browse: () => client.browse('nid:1'),
		modelStyling: () => client.modelStyling('Basic'),
		modelTemplates: () => client.modelTemplates('Basic'),
		fetchGraph: () => client.fetchGraph('/vault'),
		getDeckNames: () => client.getDeckNames(),
		buildStudyQueue: () => client.buildStudyQueue('Math', 2, 50, true),
		createQueueDeck: () => client.createQueueDeck(['arete_A']),
	};
	const app = new App();
	(app.vault.adapter as any).getBasePath = jest.fn().mockReturnValue('/vault');
	const check = new CheckService(app, settings);
	const sync = new SyncService(app, settings, { dir: 'plugin' });

	const pending = [
		...Object.values(calls).map((call) => call()),
		check.getCheckResult('/vault/A.md'),
		check.runFix('/vault/A.md'),
		sync.runSync(false, '/vault/A.md', true, jest.fn()),
		sync.runSync(true, null, false, jest.fn(), async () => true),
	];
	await Promise.allSettled(pending);

	const prefix = resolvePythonCommand(settings).args.length;
	const spawned = (spawn as jest.Mock).mock.calls;
	const lines = spawned.map((c) => (c[1] as string[]).slice(prefix));
	const vaultRoots = spawned.map((c) => c[2]?.env?.ARETE_VAULT_ROOT);
	return { lines, vaultRoots, clientMethods: Object.keys(calls) };
}

describe('plugin command lines against the registered CLI', () => {
	const cli = readCli();

	beforeEach(() => jest.clearAllMocks());

	test('the Typer sources still parse into commands', () => {
		for (const name of ['sync', 'queue', 'anki stats', 'graph export', 'vault check']) {
			expect(cli.commands.has(name)).toBe(true);
		}
		expect(cli.commands.get('anki stats')!.options).toContain('--anki-connect-url');
		expect(cli.commands.get('vault check')!.flags).toContain('--json');
		expect(cli.root.flags).toContain('--verbose');
	});

	test('every client method that spawns is covered here', async () => {
		const { clientMethods } = await pluginCommandLines();
		const helpers = [
			'constructor',
			'dispose',
			'updateSettings',
			'runAnki',
			'backendArgs',
			'runCLI',
		];
		const methods = Object.getOwnPropertyNames(AreteClient.prototype).filter(
			(m) => !helpers.includes(m),
		);
		expect(clientMethods.sort()).toEqual(methods.sort());
	});

	test('every command line names a registered command and its own options', async () => {
		jest.spyOn(console, 'error').mockImplementation(() => undefined);
		const { lines } = await pluginCommandLines();
		expect(lines).toHaveLength(14);
		expect(lines).toContainEqual(
			expect.arrayContaining(['sync', '--json', '--prune', '--confirm-plan']),
		);
		const errors = lines.flatMap((argv) =>
			check(cli, argv).map((e) => `${argv.join(' ')}: ${e}`),
		);
		expect(errors).toEqual([]);
	});

	test('every command runs with the vault as ARETE_VAULT_ROOT', async () => {
		jest.spyOn(console, 'error').mockImplementation(() => undefined);
		const { vaultRoots } = await pluginCommandLines();
		expect(vaultRoots).toHaveLength(14);
		expect(vaultRoots).toEqual(vaultRoots.map(() => '/vault'));
	});

	test('a renamed command, a renamed option and a stray argument are caught', () => {
		expect(check(cli, ['anki', 'model-style', 'Basic'])).toEqual([
			'no command "arete anki model-style"',
		]);
		expect(check(cli, ['anki', 'stats', '--note-ids', '[1]'])).toEqual([
			'"arete anki stats" has no option --note-ids',
		]);
		expect(check(cli, ['anki', 'decks', 'extra'])).toEqual([
			'"arete anki decks" takes 0 arguments, got 1',
		]);
		expect(check(cli, ['--verbose', 'sync', '--prune', '/v'])).toEqual([]);
	});
});
