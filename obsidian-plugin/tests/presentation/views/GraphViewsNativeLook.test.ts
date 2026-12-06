import { LocalGraphView } from '@/presentation/views/LocalGraphView';
import { GlobalGraphView } from '@/presentation/views/GlobalGraphView';
import { createSizedDomElement as element } from '../../helpers/domMock';

let setTooltip: jest.Mock;
beforeEach(() => {
	setTooltip = jest.fn();
	jest.requireMock('obsidian').setTooltip = setTooltip;
});

const tips = () => setTooltip.mock.calls.map((c) => c[1]);

describe('LocalGraphView native look', () => {
	function make() {
		const view: any = new LocalGraphView({} as any, {
			dependencyResolver: { buildGraph: jest.fn().mockResolvedValue(undefined) } as any,
			getCardContext: jest.fn(),
			setCardContext: jest.fn(),
		});
		view.container = element('div');
		view.refresh = jest.fn();
		return view;
	}

	it('marks toolbar toggles active with is-active on click', () => {
		const view = make();
		view.renderToolbar();
		const toolbar = view.container.createDiv.mock.results[0].value;
		const toggles = toolbar.createDiv.mock.results.map((r: any) => r.value);
		const [, render, related, dimension, cluster] = toggles;
		render._listeners.click();
		expect(render.classes.has('is-active')).toBe(true);
		render._listeners.click();
		expect(render.classes.has('is-active')).toBe(false);
		related._listeners.click(); // showRelated starts true
		expect(related.classes.has('is-active')).toBe(false);
		dimension._listeners.click();
		expect(dimension.classes.has('is-active')).toBe(true);
		cluster._listeners.click();
		expect(cluster.classes.has('is-active')).toBe(true);
	});

	it('paints 3D from the theme once per drawing and repaints in place on a theme change', () => {
		const view = make();
		const canvas = element('div');
		const win = {
			getComputedStyle: jest.fn((probe: any) => ({
				color: `rgb(0, 0, 0) /* ${probe.style.color} */`,
			})),
		};
		canvas.win = win;
		view.render3DGraph(canvas, [], []);
		const graph = view.graph3D;
		const resolvedOnce = win.getComputedStyle.mock.calls.length;
		expect(resolvedOnce).toBe(7);
		const accessor = graph.nodeColor.mock.calls.at(-1)[0];
		expect(accessor({ group: 'center' })).not.toBe(accessor({ group: 'prereq' }));
		const builds = graph.graphData.mock.calls.length;
		accessor({ group: 'related' });
		accessor({ group: 'dependent' });
		expect(win.getComputedStyle.mock.calls.length).toBe(resolvedOnce); // not per node

		view.repaint3D();
		expect(win.getComputedStyle.mock.calls.length).toBe(resolvedOnce * 2);
		expect(graph.graphData.mock.calls.length).toBe(builds); // not rebuilt
		expect(graph.backgroundColor).toHaveBeenCalledTimes(2);
	});

	it('forgets the repaint when the drawing is released', () => {
		const view = make();
		view.render3DGraph(element('div'), [], []);
		expect(view.repaint3D).not.toBeNull();
		view.releaseDrawing();
		expect(view.repaint3D).toBeNull();
	});

	it('styles the 3D hover card with classes', () => {
		const view = make();
		view.render3DGraph(element('div', { offsetLeft: 0, offsetTop: 0 }), [], []);
		view.graph3D.onNodeHover.mock.calls[0][0]({ id: 'a', title: 't', filePath: 'A.md' });
		const card = view.tooltipContainer.createDiv.mock.calls[0][0];
		expect(card.cls).toContain('mod-3d');
		expect(view.tooltipContainer.addClass).toHaveBeenCalledWith('is-visible');
	});
});

describe('GlobalGraphView native look', () => {
	function make() {
		const view: any = new GlobalGraphView({} as any, { dependencyResolver: {} as any });
		view.toolbarEl = element('div');
		view.graphContainer = element('div');
		view.detailPanel = element('div');
		return view;
	}

	it('marks active toggles with is-active and shows clustering toggle in card mode', () => {
		const view = make();
		view.viewMode = 'card';
		view.showRelated = true;
		view.renderMode = '3d';
		view.renderToolbar();
		const made = view.toolbarEl.createDiv.mock.calls.map((c: any) => c[0].cls);
		expect(made.filter((c: string) => c.includes('is-active'))).toHaveLength(4);
		expect(tips()).toContain('Toggle clustering by file');
		expect(tips()).toContain('Switch to file mode');
	});

	it('paints 3D from the theme once per drawing and repaints in place on a theme change', () => {
		const view = make();
		view.graphData = {
			files: [{ path: 'a.md', basename: 'a', cardCount: 1, cardIds: ['x'] }],
			cards: [{ id: 'x', title: 'x', filePath: 'a.md', lineNumber: 1 }],
			requiresEdges: [],
			relatedEdges: [],
		};
		const win = { getComputedStyle: jest.fn(() => ({ color: 'rgb(9, 9, 9)' })) };
		view.graphContainer.win = win;
		view.renderFile3D();
		const graph = view.graph3D;
		expect(win.getComputedStyle).toHaveBeenCalledTimes(7);
		expect(graph.linkColor.mock.calls.at(-1)[0]()).toBe('rgb(9, 9, 9)');
		expect(win.getComputedStyle).toHaveBeenCalledTimes(7);
		view.repaint3D();
		expect(win.getComputedStyle).toHaveBeenCalledTimes(14);
		expect(graph.graphData).toHaveBeenCalledTimes(1);
		view.stopSimulation();
		expect(view.repaint3D).toBeNull();
	});
});
