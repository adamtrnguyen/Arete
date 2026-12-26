/**
 * The one place the 3D graph library is loaded, and the one place theme colours are
 * resolved for it. Both graph views draw through this module.
 */

import { createRequire } from 'module';

/** 3d-force-graph's kapsule call form: `ForceGraph3D()(element)`. */
export type ForceGraph3DFactory = () => (element: HTMLElement) => ForceGraph3DInstance;

/**
 * The 3d-force-graph instance methods the views call; each setter returns the instance.
 * The package's own typings import three's, which this project does not install.
 */
export type ForceGraph3DInstance = {
	[K in
		| 'width'
		| 'height'
		| 'backgroundColor'
		| 'graphData'
		| 'nodeLabel'
		| 'nodeColor'
		| 'nodeVal'
		| 'linkColor'
		| 'linkWidth'
		| 'linkDirectionalArrowLength'
		| 'linkDirectionalArrowRelPos'
		| 'onNodeClick'
		| 'onNodeHover'
		| 'd3Force'
		| 'zoomToFit']: (...args: any[]) => ForceGraph3DInstance;
} & {
	_destructor?: () => void;
	pauseAnimation?: () => ForceGraph3DInstance | void;
	resumeAnimation?: () => ForceGraph3DInstance | void;
	renderer?: () => { forceContextLoss?: () => void; domElement?: HTMLCanvasElement } | undefined;
};

/**
 * Pause the 3D WebGL animation loop while the canvas is collapsed (`0x0`) or its
 * host document is hidden, and resume it once both are visible again.
 */
export function syncForceGraph3DAnimation(
	graph: ForceGraph3DInstance | null | undefined,
	host: HTMLElement | null | undefined,
	canvasHidden: boolean,
): void {
	if (!graph) return;
	const hostDoc = host?.doc ?? host?.ownerDocument ?? activeDocument;
	if (canvasHidden || hostDoc.hidden) {
		graph.pauseAnimation?.();
	} else {
		graph.resumeAnimation?.();
	}
}

/**
 * Tear down a 3d-force-graph instance and release its WebGL context so repeated 2D/3D
 * toggles or note switches do not exhaust Chromium's WebGL context cap.
 */
export function destroyForceGraph3D(graph: ForceGraph3DInstance | null | undefined): void {
	if (!graph) return;
	const renderer = graph.renderer?.();
	graph._destructor?.();
	renderer?.forceContextLoss?.();
	renderer?.domElement?.remove?.();
}

const HTML_ESCAPE_MAP: Record<string, string> = {
	'&': '&amp;',
	'<': '&lt;',
	'>': '&gt;',
	'"': '&quot;',
	"'": '&#39;',
};

/**
 * Escape plain text before returning it from `3d-force-graph`'s `nodeLabel`:
 * `float-tooltip` inserts string labels through `innerHTML`, so unescaped card
 * titles or note names would execute HTML/JS in Obsidian's Electron renderer.
 */
export function escapeTooltipHtml(text: string): string {
	return text.replace(/[&<>"']/g, (ch) => HTML_ESCAPE_MAP[ch]);
}

let sidecarBundlePath: string | null = null;

/**
 * Point `loadForceGraph3D()` at the sibling `force-graph-3d.js` bundle emitted alongside
 * `main.js`. Keeping 3d-force-graph + three.js in a sidecar cuts plugin startup compile
 * time by ~60% while loading it on demand on the first 3D render.
 */
export function configureForceGraph3DPath(bundlePath: string | null): void {
	sidecarBundlePath = bundlePath;
}

/**
 * Load `3d-force-graph` on the first 3D render rather than at module top: prefers the
 * sibling `force-graph-3d.js` sidecar bundle when configured, falling back to Node
 * module resolution (used in Jest and when no sidecar path is set).
 */
export function loadForceGraph3D(): ForceGraph3DFactory {
	let mod: ForceGraph3DFactory | { default: ForceGraph3DFactory } | undefined;
	if (sidecarBundlePath) {
		try {
			mod = createRequire(sidecarBundlePath)(sidecarBundlePath) as
				| ForceGraph3DFactory
				| { default: ForceGraph3DFactory };
		} catch (err) {
			console.warn(
				'[Arete] Sidecar force-graph-3d.js unavailable, falling back to require:',
				err,
			);
		}
	}
	if (!mod) {
		mod = require('3d-force-graph') as ForceGraph3DFactory | { default: ForceGraph3DFactory };
	}
	return 'default' in mod ? mod.default : mod;
}

/** The colours a 3D drawing needs, as strings three.js can parse. */
export interface GraphColors {
	/** Scene background: the pane colour, so the canvas sits in the theme. */
	background: string;
	/** `--graph-node` */
	node: string;
	/** `--graph-node-focused` */
	focused: string;
	/** `--graph-node-unresolved` */
	unresolved: string;
	/** `--graph-line` */
	line: string;
	/** `--color-green` */
	green: string;
	/** `--color-orange` */
	orange: string;
}

/** Variable behind each colour, with the value used where Obsidian does not define it. */
const COLOR_VARS: Record<keyof GraphColors, [name: string, fallback: string]> = {
	background: ['--background-primary', '#1e1e1e'],
	node: ['--graph-node', '#999999'],
	focused: ['--graph-node-focused', '#a88bfa'],
	unresolved: ['--graph-node-unresolved', '#666666'],
	line: ['--graph-line', '#555555'],
	green: ['--color-green', '#08b94e'],
	orange: ['--color-orange', '#e9973f'],
};

/** `rgb()`, `rgba()` or `#hex`: forms three.js and 3d-force-graph read as they are. */
const DIRECT_FORM = /^(rgba?\(|#)/i;

/**
 * Rewrite a computed colour that three.js may not parse (`color(srgb …)`, `oklch(…)`) as
 * `rgba(…)`, by painting it on a one-pixel canvas. Null when no canvas is available.
 */
function viaCanvas(css: string, doc: Document): string | null {
	try {
		const canvas = doc.createElement('canvas');
		canvas.width = 1;
		canvas.height = 1;
		const ctx = canvas.getContext('2d', {
			willReadFrequently: true,
		});
		if (!ctx) return null;
		ctx.fillStyle = css;
		ctx.fillRect(0, 0, 1, 1);
		const [r, g, b, a] = ctx.getImageData(0, 0, 1, 1).data;
		return `rgba(${r}, ${g}, ${b}, ${Math.round((a / 255) * 100) / 100})`;
	} catch {
		return null;
	}
}

/**
 * Read the theme's graph colours from `host`'s computed style.
 *
 * WebGL cannot read CSS, so a 3D drawing calls this once when it is built (and again on a
 * theme change), not per frame and not per node. Each variable is applied to a probe
 * element's `color`, so any form the theme writes (`hsl(var(--accent-h) …)`, `color-mix`,
 * a bare variable chain) arrives resolved.
 */
export function resolveGraphColors(host: HTMLElement): GraphColors {
	const out = {} as GraphColors;
	for (const key of Object.keys(COLOR_VARS) as (keyof GraphColors)[]) {
		out[key] = COLOR_VARS[key][1];
	}
	let probe: HTMLElement | null = null;
	try {
		probe = host.createSpan();
		const hostDoc = host.doc ?? host.ownerDocument ?? activeDocument;
		const computed = (host.win ?? window).getComputedStyle.bind(host.win ?? window);
		for (const key of Object.keys(COLOR_VARS) as (keyof GraphColors)[]) {
			const [name, fallback] = COLOR_VARS[key];
			probe.style.color = `var(${name}, ${fallback})`;
			const resolved = computed(probe).color;
			if (!resolved) continue;
			out[key] = DIRECT_FORM.test(resolved)
				? resolved
				: (viaCanvas(resolved, hostDoc) ?? fallback);
		}
	} catch {
		// A host that cannot be measured keeps the fallbacks.
	} finally {
		probe?.remove?.();
	}
	return out;
}

/**
 * Colour a 3D graph from the theme immediately and return a repaint callback for
 * Obsidian's `css-change` event (reads CSS variables once per repaint, never per frame).
 */
export function bindThemePaint3D(
	container: HTMLElement,
	graph: ForceGraph3DInstance,
	paint: (graph: ForceGraph3DInstance, colors: GraphColors) => unknown,
): () => void {
	const repaint = () => {
		paint(graph, resolveGraphColors(container));
	};
	repaint();
	return repaint;
}
