import { EventEmitter } from 'events';

// 1. Mock child_process and fs globally

jest.mock('child_process', () => ({
	spawn: jest.fn(),
}));

jest.mock('fs', () => ({
	appendFileSync: jest.fn(),
	readFileSync: jest.fn(),
	writeFileSync: jest.fn(),
	existsSync: jest.fn(),
	promises: {
		stat: jest.fn().mockRejectedValue(Object.assign(new Error('ENOENT'), { code: 'ENOENT' })),
		readFile: jest.fn().mockResolvedValue(Buffer.alloc(0)),
		writeFile: jest.fn().mockResolvedValue(undefined),
		appendFile: jest.fn().mockResolvedValue(undefined),
	},
}));

// Mock CodeMirror packages to avoid DOM-dependency crashes
jest.mock('@codemirror/view', () => ({
	EditorView: class {
		dispatch() {}
		destroy() {}
	},
	lineNumbers: jest.fn(),
	keymap: { of: jest.fn() },
	Decoration: {
		line: jest.fn().mockReturnValue({ range: jest.fn() }),
		mark: jest.fn().mockReturnValue({ range: jest.fn() }),
		set: jest.fn().mockReturnValue({}),
		none: {},
	},
	ViewPlugin: { fromClass: jest.fn().mockReturnValue({}) },
	GutterMarker: class {},
	gutter: jest.fn(),
}));
jest.mock('@codemirror/state', () => ({
	EditorState: {
		create: jest.fn().mockReturnValue({}),
		transaction: jest.fn(),
	},
	Annotation: { define: jest.fn() },
	Facet: { define: jest.fn() },
	StateEffect: {
		define: jest.fn().mockReturnValue({}),
	},
	StateField: {
		define: jest.fn().mockReturnValue({}),
	},
}));
jest.mock('@codemirror/commands', () => ({
	defaultKeymap: [] as any[],
	history: jest.fn(),
	historyKeymap: [] as any[],
}));
jest.mock('@codemirror/lang-yaml', () => ({
	yaml: jest.fn(),
}));

// Mock Document and Window for TemplateRenderer
if (typeof document === 'undefined') {
	const mockDoc = {
		createElement: jest.fn().mockImplementation(() => ({
			style: { tabSize: '4' },
			appendChild: jest.fn(),
			removeChild: jest.fn(),
			setAttribute: jest.fn(),
			styleSheets: [],
			ownerDocument: null,
			innerHTML: '',
		})),
		createTextNode: jest.fn().mockReturnValue({}),
		body: {
			appendChild: jest.fn(),
			removeChild: jest.fn(),
		},
		documentElement: {
			style: { tabSize: '4' },
		},
		head: {
			appendChild: jest.fn(),
		},
		addEventListener: jest.fn(),
		removeEventListener: jest.fn(),
	};
	(global as any).document = mockDoc;
	(global as any).activeDocument = mockDoc;
	(global as any).window = {
		document: mockDoc,
		navigator: { userAgent: 'node' },
		addEventListener: jest.fn(),
		removeEventListener: jest.fn(),
		setTimeout: (...args: any[]) => (globalThis.setTimeout as any)(...args),
		clearTimeout: (...args: any[]) => (globalThis.clearTimeout as any)(...args),
		requestAnimationFrame: jest.fn().mockImplementation((cb) => setTimeout(cb, 0)),
		cancelAnimationFrame: jest.fn().mockImplementation((id) => clearTimeout(id)),
		history: {},
		performance: { now: jest.fn().mockReturnValue(0) },
		location: {},
		screen: {},
		getComputedStyle: jest.fn().mockReturnValue({ tabSize: '4' }),
	};
	(global as any).navigator = (global as any).window.navigator;
	(global as any).Node = class {};
	(global as any).HTMLElement = class {};
	(global as any).MutationObserver = class {
		observe() {}
		disconnect() {}
	};
}
if (typeof (global as any).activeDocument === 'undefined') {
	(global as any).activeDocument = document;
}

// Mock factories that return fresh instances
export const createMockElement = (tag?: string, opts?: any): any => {
	const el: any = {
		tag,
		style: {},
		scrollHeight: 100,
		addClass: jest.fn().mockReturnThis(),
		removeClass: jest.fn().mockReturnThis(),
		toggleClass: jest.fn().mockReturnThis(),
		hide: jest.fn().mockReturnThis(),
		show: jest.fn().mockReturnThis(),
		empty: jest.fn().mockReturnThis(),
		setText: jest.fn().mockReturnThis(),
		setButtonText: jest.fn().mockReturnThis(),
		setDisabled: jest.fn().mockReturnThis(),
		focus: jest.fn(),
		addEventListener: jest.fn().mockImplementation(function (this: any, name, cb) {
			this._listeners = this._listeners || {};
			this._listeners[name] = cb;
			return this;
		}),
		createDiv: jest.fn().mockImplementation((o) => createMockElement('div', o)),
		createEl: jest.fn().mockImplementation((t, o) => createMockElement(t, o)),
		createSpan: jest.fn().mockImplementation((o) => createMockElement('span', o)),
		appendChild: jest.fn().mockReturnThis(),
		removeChild: jest.fn().mockReturnThis(),
		...opts,
	};
	return el;
};

export const createMockSetting = (): any => {
	const mock: any = {
		setName: jest.fn().mockReturnThis(),
		setDesc: jest.fn().mockReturnThis(),
		setHeading: jest.fn().mockReturnThis(),
		addText: jest.fn().mockImplementation((cb: any) => {
			const inputEl = createMockElement('input');
			const mockText: any = {
				inputEl,
				value: '',
				setPlaceholder: jest.fn().mockReturnThis(),
				setValue: jest.fn().mockImplementation((v: string) => {
					mockText.value = v;
					inputEl.value = v;
					return mockText;
				}),
				onChange: jest.fn().mockImplementation((ocb: any) => {
					mockText._onChange = ocb;
					return mockText;
				}),
			};
			cb(mockText);
			mock.mockText = mockText;
			return mock;
		}),
		addToggle: jest.fn().mockImplementation((cb: any) => {
			const mockToggle: any = {
				setValue: jest.fn().mockReturnThis(),
				onChange: jest.fn().mockImplementation((ocb: any) => {
					mockToggle._onChange = ocb;
					return mockToggle;
				}),
			};
			cb(mockToggle);
			mock.mockToggle = mockToggle;
			return mock;
		}),
		addDropdown: jest.fn().mockImplementation((cb: any) => {
			const selectEl = createMockElement('select');
			const mockDropdown: any = {
				selectEl,
				options: [] as Array<{ value: string; text: string }>,
				value: '',
				addOption: jest.fn().mockImplementation((value: string, text: string) => {
					mockDropdown.options.push({ value, text });
					return mockDropdown;
				}),
				setValue: jest.fn().mockImplementation((v: string) => {
					mockDropdown.value = v;
					selectEl.value = v;
					return mockDropdown;
				}),
				onChange: jest.fn().mockImplementation((ocb: any) => {
					mockDropdown._onChange = ocb;
					return mockDropdown;
				}),
			};
			cb(mockDropdown);
			mock.mockDropdown = mockDropdown;
			return mock;
		}),
		addSlider: jest.fn().mockImplementation((cb: any) => {
			const mockSlider: any = {
				setLimits: jest.fn().mockReturnThis(),
				setValue: jest.fn().mockReturnThis(),
				setDynamicTooltip: jest.fn().mockReturnThis(),
				onChange: jest.fn().mockImplementation((ocb: any) => {
					mockSlider._onChange = ocb;
					return mockSlider;
				}),
			};
			cb(mockSlider);
			mock.mockSlider = mockSlider;
			return mock;
		}),
		addButton: jest.fn().mockImplementation((cb: any) => {
			const mockButton: any = {
				setButtonText: jest.fn().mockReturnThis(),
				setWarning: jest.fn().mockReturnThis(),
				onClick: jest.fn().mockImplementation((ocb: any) => {
					mockButton._onClick = ocb;
					return mockButton;
				}),
			};
			cb(mockButton);
			mock.mockButton = mockButton;
			return mock;
		}),
	};
	return mock;
};

// Make factories available to jest.mock
(global as any).mockCreateMockElement = createMockElement;
(global as any).mockCreateMockSetting = createMockSetting;

jest.mock('obsidian', () => {
	class Component {
		_loaded = false;
		private children: Component[] = [];
		private callbacks: Array<() => void> = [];
		load() {
			if (this._loaded) return;
			this._loaded = true;
			this.onload();
			for (const child of [...this.children]) child.load();
		}
		onload() {}
		onunload() {}
		addChild<T extends Component>(child: T): T {
			this.children.push(child);
			if (this._loaded) child.load();
			return child;
		}
		removeChild<T extends Component>(child: T): T {
			this.children = this.children.filter((c) => c !== child);
			child.unload();
			return child;
		}
		register(callback: () => void) {
			this.callbacks.push(callback);
		}
		registerDomEvent(el: any, type: string, callback: any, options?: any) {
			el.addEventListener(type, callback, options);
			this.register(() => el.removeEventListener(type, callback, options));
		}
		unload() {
			if (!this._loaded) return;
			this._loaded = false;
			this.children.splice(0).forEach((c) => c.unload());
			this.callbacks.splice(0).forEach((cb) => cb());
			this.onunload();
		}
	}
	const Platform = { isMacOS: false, isMobile: false };
	return {
		Component,
		App: jest.fn().mockImplementation(() => ({
			vault: {
				configDir: '.obsidian',
				adapter: {
					getBasePath: jest.fn(),
					exists: jest.fn().mockResolvedValue(false),
					read: jest.fn().mockResolvedValue(''),
					write: jest.fn().mockResolvedValue(undefined),
				},
				getMarkdownFiles: jest.fn().mockReturnValue([]),
				read: jest.fn(),
				process: jest.fn(),
				on: jest.fn(),
			},
			workspace: {
				getActiveFile: jest.fn(),
				getActiveViewOfType: jest.fn(),
				on: jest.fn(),
				onLayoutReady: jest.fn().mockImplementation((cb) => cb()),
				getLeavesOfType: jest.fn().mockReturnValue([]),
			},
			metadataCache: {
				getFileCache: jest.fn(),
				getFirstLinkpathDest: jest.fn(),
				on: jest.fn(),
			},
			fileManager: {
				processFrontMatter: jest.fn(),
			},
		})),
		Plugin: class {
			app: any;
			manifest: any;
			constructor(app: any, manifest: any) {
				this.app = app;
				this.manifest = manifest;
			}
			addStatusBarItem() {
				return (global as any).mockCreateMockElement('div');
			}
			addRibbonIcon() {
				return (global as any).mockCreateMockElement('div');
			}
			addCommand(cmd: any) {
				(global as any).registeredCommands = (global as any).registeredCommands || {};
				(global as any).registeredCommands[cmd.id] = cmd;
				return cmd;
			}
			addSettingTab() {
				return {};
			}
			loadData() {
				return Promise.resolve({});
			}
			saveData() {
				return Promise.resolve();
			}
			registerEvent() {
				/* no-op */
			}
			registerView() {
				/* no-op */
			}
			registerEditorExtension() {
				/* no-op */
			}
			registerObsidianProtocolHandler() {
				/* no-op */
			}
		},
		PluginSettingTab: class {
			app: any;
			plugin: any;
			containerEl = (global as any).mockCreateMockElement('div');
			constructor(app: any, plugin: any) {
				this.app = app;
				this.plugin = plugin;
			}
		},
		Setting: jest.fn().mockImplementation(() => (global as any).mockCreateMockSetting()),
		Notice: jest.fn(),
		SearchComponent: class {
			setPlaceholder = jest.fn().mockReturnThis();
			setValue = jest.fn().mockReturnThis();
			onChange = jest.fn().mockReturnThis();
		},
		Platform,
		// Tests flip `Platform.isMacOS`; `Keymap.isModEvent` reads it as the real one does.
		Keymap: {
			isModEvent: (evt: { metaKey?: boolean; ctrlKey?: boolean }) =>
				Platform.isMacOS ? !!evt.metaKey : !!evt.ctrlKey,
		},
		Modal: class {
			app: any;
			scope = { register: jest.fn() };
			contentEl = (global as any).mockCreateMockElement('div');
			modalEl = (global as any).mockCreateMockElement('div');
			constructor(app: any) {
				this.app = app;
			}
			setTitle = jest.fn().mockReturnThis();
			open() {
				/* no-op */
			}
			close() {
				/* no-op */
			}
		},
		ButtonComponent: class {
			static instances: any[] = [];
			buttonEl = (global as any).mockCreateMockElement('button');
			clickHandler?: () => unknown;
			constructor(public containerEl: any) {
				(this.constructor as any).instances.push(this);
			}
			setButtonText = jest.fn().mockReturnThis();
			setClass = jest.fn().mockReturnThis();
			setIcon = jest.fn().mockReturnThis();
			setCta = jest.fn().mockReturnThis();
			setWarning = jest.fn().mockReturnThis();
			setDisabled = jest.fn().mockReturnThis();
			setTooltip = jest.fn().mockReturnThis();
			onClick = jest.fn().mockImplementation((cb: () => unknown) => {
				this.clickHandler = cb;
				return this;
			});
		},
		ExtraButtonComponent: class {
			static instances: any[] = [];
			extraSettingsEl = (global as any).mockCreateMockElement('div');
			clickHandler?: () => unknown;
			icon?: string;
			tooltip?: string;
			constructor(public containerEl: any) {
				(this.constructor as any).instances.push(this);
			}
			setIcon = jest.fn().mockImplementation((icon: string) => {
				this.icon = icon;
				return this;
			});
			setTooltip = jest.fn().mockImplementation((tooltip: string) => {
				this.tooltip = tooltip;
				return this;
			});
			setDisabled = jest.fn().mockReturnThis();
			onClick = jest.fn().mockImplementation((cb: () => unknown) => {
				this.clickHandler = cb;
				return this;
			});
		},
		setTooltip: jest.fn(),
		FileSystemAdapter: class {},
		setIcon: jest.fn(),
		MarkdownView: class {},
		Editor: class {},
		TFile: class {},
		ItemView: class extends Component {
			contentEl = (global as any).mockCreateMockElement('div');
			constructor(_leaf: any) {
				super();
				this.load();
			}
		},
		MarkdownRenderer: {
			render: jest.fn(),
		},
		WorkspaceLeaf: class {},
		requestUrl: jest.fn(),
		// Real YAML loader and serializer so tests round-trip the YAML they write.
		parseYaml: (text: string) => jest.requireActual('js-yaml').load(text),
		stringifyYaml: (obj: any) => jest.requireActual('js-yaml').dump(obj),
	};
});

export const createMockChildProcess = () => {
	const child: any = new EventEmitter();
	child.stdin = { write: jest.fn(), end: jest.fn(), on: jest.fn() };
	child.stdout = Object.assign(new EventEmitter(), { setEncoding: jest.fn() });
	child.stderr = Object.assign(new EventEmitter(), { setEncoding: jest.fn() });
	child.unref = jest.fn();
	child.kill = jest.fn();
	return child;
};

/**
 * Run a file's tests as on Linux, whatever the host: how Arete is started (the python3
 * default, path separators, the PATH key) depends on process.platform and the environment.
 * process.env becomes a plain copy with PATH spelled as Linux spells it (Windows has
 * `Path`). Windows has its own tests.
 */
export function onLinux(): void {
	let saved: PropertyDescriptor | undefined;
	let savedEnv: NodeJS.ProcessEnv;
	beforeEach(() => {
		saved = Object.getOwnPropertyDescriptor(process, 'platform');
		Object.defineProperty(process, 'platform', { value: 'linux' });
		savedEnv = process.env;
		const env: NodeJS.ProcessEnv = { ...savedEnv };
		const key = Object.keys(env).find((k) => k.toUpperCase() === 'PATH');
		if (key && key !== 'PATH') {
			env.PATH = env[key];
			delete env[key];
		}
		process.env = env;
	});
	afterEach(() => {
		if (saved) Object.defineProperty(process, 'platform', saved);
		process.env = savedEnv;
	});
}
