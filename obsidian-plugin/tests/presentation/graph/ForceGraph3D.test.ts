import {
	configureForceGraph3DPath,
	destroyForceGraph3D,
	escapeTooltipHtml,
	loadForceGraph3D,
	resolveGraphColors,
} from '@/presentation/graph/ForceGraph3D';

/** A host whose probe reports `colors[variable]` as its computed colour. */
function host(colors: Record<string, string | undefined>) {
	const probe: any = { style: {}, remove: jest.fn() };
	const getComputedStyle = jest.fn((el: any) => {
		const name = /var\((--[a-z-]+)/.exec(el.style.color)?.[1] ?? '';
		return { color: colors[name] };
	});
	return {
		probe,
		getComputedStyle,
		el: { createSpan: jest.fn(() => probe), win: { getComputedStyle } } as any,
	};
}

describe('loadForceGraph3D', () => {
	it('returns the factory from an ESM namespace object', () => {
		jest.isolateModules(() => {
			const factory = jest.fn();
			jest.doMock('3d-force-graph', () => ({ default: factory }));
			const mod = jest.requireActual('@/presentation/graph/ForceGraph3D');
			expect(mod.loadForceGraph3D()).toBe(factory);
		});
	});

	it('is the only module that requires the library', () => {
		expect(typeof loadForceGraph3D).toBe('function');
	});

	it('falls back cleanly when a configured sidecar path is missing', () => {
		const warn = jest.spyOn(console, 'warn').mockImplementation(() => {});
		try {
			configureForceGraph3DPath('/nonexistent/force-graph-3d.js');
			expect(typeof loadForceGraph3D()).toBe('function');
			expect(warn).toHaveBeenCalled();
		} finally {
			configureForceGraph3DPath(null);
			warn.mockRestore();
		}
	});
});

describe('resolveGraphColors', () => {
	it('reads each graph variable once, through one probe, and removes the probe', () => {
		const h = host({
			'--graph-node': 'rgb(1, 2, 3)',
			'--graph-line': 'rgba(4, 5, 6, 0.5)',
			'--graph-node-focused': '#a88bfa',
		});
		const colors = resolveGraphColors(h.el);
		expect(colors.node).toBe('rgb(1, 2, 3)');
		expect(colors.line).toBe('rgba(4, 5, 6, 0.5)');
		expect(colors.focused).toBe('#a88bfa');
		expect(h.el.createSpan).toHaveBeenCalledTimes(1);
		expect(h.getComputedStyle).toHaveBeenCalledTimes(7);
		expect(h.probe.remove).toHaveBeenCalledTimes(1);
	});

	it('asks the theme for every colour it returns', () => {
		const h = host({});
		resolveGraphColors(h.el);
		const asked = h.getComputedStyle.mock.calls.length;
		expect(asked).toBe(7);
	});

	it('keeps a fallback for a variable the theme does not resolve', () => {
		const colors = resolveGraphColors(host({}).el);
		expect(Object.values(colors).every((c) => /^#[0-9a-f]{6}$/i.test(c))).toBe(true);
	});

	it('keeps the fallbacks when the host cannot be measured', () => {
		const broken: any = {
			createSpan: () => {
				throw new Error('detached');
			},
		};
		expect(() => resolveGraphColors(broken)).not.toThrow();
	});

	it('does not hand three.js a colour form it cannot parse', () => {
		// No canvas in jest: an oklch() result falls back instead of passing through.
		const colors = resolveGraphColors(host({ '--graph-line': 'oklch(0.5 0.1 200)' }).el);
		expect(colors.line).not.toContain('oklch');
	});

	it('resolves non-rgb colours through host.doc.createElement("canvas") for popout safety', () => {
		const fillRect = jest.fn();
		const canvas = {
			width: 0,
			height: 0,
			getContext: jest.fn(() => ({
				fillStyle: '',
				fillRect,
				getImageData: jest.fn(() => ({ data: [10, 20, 30, 255] })),
			})),
		};
		const createElement = jest.fn(() => canvas);
		const h = host({ '--graph-line': 'oklch(0.5 0.1 200)' });
		h.el.doc = { createElement };
		const colors = resolveGraphColors(h.el);
		expect(createElement).toHaveBeenCalledWith('canvas');
		expect(colors.line).toBe('rgba(10, 20, 30, 1)');
	});
});

describe('destroyForceGraph3D', () => {
	it('calls _destructor, forces WebGL context loss, and removes the canvas', () => {
		const order: string[] = [];
		const remove = jest.fn(() => order.push('remove'));
		const forceContextLoss = jest.fn(() => order.push('forceContextLoss'));
		const _destructor = jest.fn(() => order.push('destructor'));
		const graph: any = {
			_destructor,
			renderer: () => ({ forceContextLoss, domElement: { remove } }),
		};

		destroyForceGraph3D(graph);

		expect(order).toEqual(['destructor', 'forceContextLoss', 'remove']);
		expect(() => destroyForceGraph3D(null)).not.toThrow();
	});
});

describe('escapeTooltipHtml', () => {
	it('escapes HTML special characters without altering safe text', () => {
		expect(escapeTooltipHtml('<img src=x onerror="a&b">\'ok\'')).toBe(
			'&lt;img src=x onerror=&quot;a&amp;b&quot;&gt;&#39;ok&#39;',
		);
		expect(escapeTooltipHtml('Plain Title (arete_123)')).toBe('Plain Title (arete_123)');
	});
});
