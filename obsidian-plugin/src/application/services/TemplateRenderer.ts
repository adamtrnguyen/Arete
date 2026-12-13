import Mustache from 'mustache';
import { AnkiModelSource } from '@/domain/ports';
import { clozeOrdinals, renderCloze } from '@/domain/cloze';
import { App, Component, MarkdownRenderer } from 'obsidian';
import { debugLog } from '@/domain/debugLog';

interface ModelData {
	css: string;
	templates: Record<string, { Front: string; Back: string }>;
}

export class TemplateRenderer {
	private repo: AnkiModelSource;
	private cache: Map<string, ModelData> = new Map();
	private cacheEpoch = 0;
	private pendingModels = new Map<string, Promise<void>>();
	private static queues = new WeakMap<AnkiModelSource, Promise<void>>();
	private app: App;
	private mode: 'obsidian' | 'anki' = 'obsidian';

	constructor(app: App, repo: AnkiModelSource) {
		this.app = app;
		this.repo = repo;
	}

	setMode(mode: 'obsidian' | 'anki') {
		this.mode = mode;
	}

	/** Forget the loaded note types, so the next render fetches them from Anki again. */
	clearModelCache(): void {
		this.cacheEpoch++;
		this.cache.clear();
		this.pendingModels.clear();
	}

	/**
	 * Every variable name the templates can look up, sections included, or null when a
	 * template does not parse. Fields outside this set cannot change the rendered card.
	 */
	private static referencedNames(templates: string[]): Set<string> | null {
		const names = new Set<string>();
		const walk = (tokens: any[]) => {
			for (const token of tokens) {
				if (['name', '&', '#', '^'].includes(token[0])) {
					const name = String(token[1]);
					for (const n of [name, name.split('.')[0]]) {
						names.add(n);
						names.add(n.trim());
					}
				}
				if (Array.isArray(token[4])) walk(token[4]);
			}
		};
		try {
			for (const tmpl of templates) walk(Mustache.parse(tmpl));
		} catch {
			return null;
		}
		return names;
	}

	private static escapeHtml(text: string): string {
		return text
			.replace(/&/g, '&amp;')
			.replace(/</g, '&lt;')
			.replace(/>/g, '&gt;')
			.replace(/"/g, '&quot;');
	}

	/**
	 * Rewrite Anki's field filters, which Mustache cannot evaluate ({{cloze:F}},
	 * {{type:F}}, {{text:F}}), into plain variables whose values are computed here.
	 * The values are raw field text, so they go through the markdown renderer with the
	 * other fields and math inside a cloze still renders. Cloze shows the lowest cN.
	 */
	private static expandFilters(
		tmpl: string,
		fields: Record<string, string>,
		side: 'Front' | 'Back',
		derived: Record<string, string>,
		mode: 'obsidian' | 'anki',
	): string {
		return tmpl.replace(
			/\{\{\s*((?:(?:cloze|type|text|hint):\s*)+)([^}]+?)\s*\}\}/g,
			(_match, rawChain: string, field: string) => {
				const filters = rawChain
					.split(':')
					.map((f) => f.trim())
					.filter(Boolean);
				// Use a unique index so fields like "Back Extra" vs "Back-Extra" or non-ASCII names never collide.
				const key = `__arete_filter_${Object.keys(derived).length}`;
				let value = fields[field] ?? '';
				// Apply filters right-to-left (innermost first), matching Anki.
				for (let i = filters.length - 1; i >= 0; i--) {
					const kind = filters[i];
					if (kind === 'cloze') {
						value = renderCloze(value, clozeOrdinals(value)[0] ?? 1, side);
					} else if (kind === 'type') {
						value =
							side === 'Front'
								? '<span class="arete-type-answer">type answer</span>'
								: value;
					} else if (kind === 'hint') {
						const summary = TemplateRenderer.escapeHtml(field);
						// Blank lines inside <details> let CommonMark/Obsidian parse inner Markdown and math.
						value = value
							? mode === 'obsidian'
								? `<details class="arete-hint"><summary>${summary}</summary>\n\n${value}\n\n</details>`
								: `<details class="arete-hint"><summary>${summary}</summary>${value}</details>`
							: '';
					} else if (kind === 'text') {
						value = value.replace(/<[^>]*>/g, '');
					}
				}
				derived[key] = value;
				return `{{${key}}}`;
			},
		);
	}

	async preloadModel(modelName: string): Promise<void> {
		debugLog(`[Arete] Preloading model: ${modelName}`);
		if (this.cache.has(modelName)) {
			debugLog(`[Arete] Model ${modelName} found in cache.`);
			return;
		}

		const pending = this.pendingModels.get(modelName);
		if (pending) return pending;

		const epoch = this.cacheEpoch;
		// Each CLI request can open the same Anki collection. Serialize per repository
		// so renderers targeting the same backend do not contend, without leaking globally.
		const previous = TemplateRenderer.queues.get(this.repo) ?? Promise.resolve();
		const load = previous.then(async () => {
			try {
				const css = await this.repo.modelStyling(modelName);
				const templates = await this.repo.modelTemplates(modelName);
				if (epoch === this.cacheEpoch) {
					this.cache.set(modelName, { css, templates });
				}
			} finally {
				if (this.pendingModels.get(modelName) === load) {
					this.pendingModels.delete(modelName);
				}
			}
		});
		this.pendingModels.set(modelName, load);
		TemplateRenderer.queues.set(
			this.repo,
			load.catch((): void => undefined),
		);
		return load;
	}

	async render(
		modelName: string,
		templateType: 'Front' | 'Back',
		fields: Record<string, string>,
		opts: { sourcePath: string; component: Component; doc?: Document },
	): Promise<{ html: string; css: string } | null> {
		debugLog(`[Arete] Render request for ${modelName} (${templateType})`);
		if (!this.cache.has(modelName)) {
			await this.preloadModel(modelName);
		}

		const data = this.cache.get(modelName);
		if (!data) return null;

		// Retrieve keys of the returned templates object (e.g., ["Card 1", "Card 2"])
		const cardTypeNames = Object.keys(data.templates);
		if (cardTypeNames.length === 0) {
			console.warn(`[Arete] No card templates found for model: ${modelName}`);
			return null;
		}

		// Preview the first card template of the model (e.g., "Card 1").
		const cardTypeName = cardTypeNames[0];
		const cardTemplates = data.templates[cardTypeName];

		debugLog(`[Arete] Using Card Type: ${cardTypeName}`, cardTemplates);

		const rawTemplate = cardTemplates[templateType]; // 'Front' or 'Back'
		if (!rawTemplate) {
			console.warn(
				`[Arete] Template type '${templateType}' not found in card '${cardTypeName}'`,
			);
			return null;
		}

		const derived: Record<string, string> = {};
		const template = TemplateRenderer.expandFilters(
			rawTemplate,
			fields,
			templateType,
			derived,
			this.mode,
		);
		const frontTemplate =
			templateType === 'Back' && cardTemplates['Front']
				? TemplateRenderer.expandFilters(
						cardTemplates['Front'],
						fields,
						'Front',
						derived,
						this.mode,
					)
				: undefined;
		fields = { ...fields, ...derived };

		const view: Record<string, string> = {};

		// Render markdown for all fields first if in Obsidian mode
		const renderedFields: Record<string, string> = {};

		if (this.mode === 'obsidian') {
			// Render, all at once, only the fields the templates use: a cloze note's raw
			// field is not rendered when only its {{cloze:...}} copy appears.
			let used = TemplateRenderer.referencedNames([template]);
			if (used?.has('FrontSide') && frontTemplate) {
				used = TemplateRenderer.referencedNames([template, frontTemplate]);
			}
			const keys = Object.keys(fields).filter((key) => !used || used.has(key));
			await Promise.all(
				keys.map(async (key) => {
					const val = fields[key];
					if (!val) {
						renderedFields[key] = '';
						return;
					}

					// Create a hidden container in the host document to render into
					const doc =
						opts.doc ??
						(typeof activeDocument !== 'undefined' ? activeDocument : document);
					const dummy = doc.createElement('div');
					dummy.className = 'arete-hidden';
					doc.body.appendChild(dummy); // Attach to DOM for MathJax measurement

					try {
						// Use MarkdownRenderer to render the field value (handles MD + LaTeX)
						await MarkdownRenderer.render(
							this.app,
							val,
							dummy,
							opts.sourcePath,
							opts.component,
						);
						renderedFields[key] = dummy.innerHTML;
					} finally {
						doc.body.removeChild(dummy); // Cleanup
					}
				}),
			);
		} else {
			// Anki Mode: Pass raw fields
			Object.assign(renderedFields, fields);
		}

		Object.assign(view, renderedFields);

		debugLog('[Arete] Template Render View:', view);
		debugLog(`[Arete] Template raw (${templateType}):`, template);

		// Helper to force unescaped variables in template
		const makeUnescaped = (tmpl: string) => {
			// Replace {{Var}} with {{{Var}}} to prevent escaping HTML.
			// Leaves triple braces ({{{...}}}), sections (#/^//), unescaped (&), comments (!),
			// partials (>), and delimiters (=) untouched, even with leading whitespace.
			return tmpl.replace(/(?<!\{)\{\{(?!\s*[&#^/!>=]|\{)(.+?)\}\}(?!\})/g, '{{{$1}}}');
		};

		if (templateType === 'Back' && frontTemplate) {
			try {
				// We need Front rendered content for {{FrontSide}}
				// Also unescape the front template locally
				const frontTmpl = makeUnescaped(frontTemplate);
				const frontHtml = Mustache.render(frontTmpl, view);
				view['FrontSide'] = frontHtml;
			} catch (e) {
				console.warn('[Arete] Failed to render FrontSide', e);
			}
		}

		try {
			// Unescape the main template
			const finalTemplate = makeUnescaped(template);
			const html = Mustache.render(finalTemplate, view);
			debugLog(`[Arete] Rendered HTML (${templateType}):`, html);
			return { html, css: data.css };
		} catch (e) {
			console.error('[Arete] Mustache render error', e);
			return null;
		}
	}
}
