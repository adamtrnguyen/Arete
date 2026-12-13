import { LocalGraphView } from '@/presentation/views/LocalGraphView';
import { GlobalGraphView } from '@/presentation/views/GlobalGraphView';

beforeAll(() => {
	jest.requireMock('obsidian').setTooltip = jest.fn();
});

const element = (): any => ({
	clientWidth: 400,
	clientHeight: 300,
	style: {},
	empty: jest.fn(),
	createDiv: jest.fn(() => element()),
});

const localView = (View: any) =>
	new View({}, { dependencyResolver: {}, getCardContext: jest.fn(), setCardContext: jest.fn() });

const globalView = (View: any) => {
	const view = new View({}, { dependencyResolver: {} });
	view.graphContainer = element();
	view.graphData = {
		files: [{ path: 'a.md', basename: 'a', cardCount: 1, cardIds: ['x'] }],
		cards: [{ id: 'x', title: 'x', filePath: 'a.md', lineNumber: 1 }],
		requiresEdges: [],
		relatedEdges: [],
	};
	return view;
};

/**
 * The graph views require 3d-force-graph (and with it three.js) on the first 3D render,
 * not when their module loads.
 */
describe('graph views load 3d-force-graph lazily', () => {
	/** Run `body` with fresh view modules and a counting 3d-force-graph mock. */
	function withViews(body: (views: { local: any; global: any }) => void): number {
		let loads = 0;
		jest.isolateModules(() => {
			jest.doMock('3d-force-graph', () => {
				loads++;
				return jest.requireActual('../../mocks/3d-force-graph.mock.ts');
			});
			body({
				local: jest.requireActual('@/presentation/views/LocalGraphView').LocalGraphView,
				global: jest.requireActual('@/presentation/views/GlobalGraphView').GlobalGraphView,
			});
		});
		return loads;
	}

	it('does not require it when the view modules load', () => {
		expect(withViews(() => undefined)).toBe(0);
	});

	it('requires it on the first local 3D render', () => {
		const loads = withViews(({ local }) => {
			const view = localView(local);
			view.container = element();
			view.render3DGraph(element(), [], []);
		});
		expect(loads).toBe(1);
	});

	it('requires it on the first global 3D render', () => {
		const loads = withViews(({ global }) => globalView(global).renderFile3D());
		expect(loads).toBe(1);
	});
});

/**
 * 3d-force-graph is ESM-only, so require() returns its namespace object, not the factory.
 * The mock has that shape; these render through it.
 */
describe('3D render with an ESM-shaped 3d-force-graph', () => {
	it('gets the namespace shape from require()', () => {
		expect(Object.keys(jest.requireActual('3d-force-graph'))).toEqual(['default']);
	});

	it('draws the local graph in 3D', () => {
		const view = localView(LocalGraphView);
		view.container = element();
		view.render3DGraph(element(), [], []);
		expect(view.graph3D.graphData).toHaveBeenCalled();
	});

	it('draws the global file and card graphs in 3D', () => {
		const files = globalView(GlobalGraphView);
		files.renderFile3D();
		expect(files.graph3D.graphData).toHaveBeenCalled();
		const cards = globalView(GlobalGraphView);
		cards.renderCard3D();
		expect(cards.graph3D.graphData).toHaveBeenCalled();
	});
});

/** "Fit to View" acts on the drawing on screen, not on an earlier 2D one. */
describe('global graph Fit to View in 3D', () => {
	it.each(['renderFile3D', 'renderCard3D'])('fits the 3D camera after %s', (render) => {
		const view = globalView(GlobalGraphView);
		const fit2D = jest.fn();
		view.fitToView = fit2D; // what the last 2D drawing left behind
		view[render]();
		view.fitToView();
		expect(fit2D).not.toHaveBeenCalled();
		expect(view.graph3D.zoomToFit).toHaveBeenCalledTimes(1);
	});
});

/** 3d-force-graph passes string nodeLabel output to float-tooltip's innerHTML sink. */
describe('3D nodeLabel escapes HTML payloads', () => {
	const xss = '<img src=x onerror="alert(1)"> & \'quote\'';

	it('escapes card titles and ids in LocalGraphView 3D nodeLabel', () => {
		const view = localView(LocalGraphView);
		view.container = element();
		view.render3DGraph(
			element(),
			[{ id: 'arete_1', title: xss, filePath: 'a.md', lineNumber: 1, group: 'center' }],
			[],
		);
		const labelFn = view.graph3D.nodeLabel.mock.calls[0][0];
		const out = labelFn({ id: '<b>id</b>', title: xss });
		expect(out).not.toContain('<img');
		expect(out).not.toContain('<b>');
		expect(out).toContain('&lt;img src=x onerror=&quot;alert(1)&quot;&gt;');
		expect(out).toContain('&amp; &#39;quote&#39;');
	});

	it('escapes basenames in GlobalGraphView file 3D nodeLabel', () => {
		const view = globalView(GlobalGraphView);
		view.renderFile3D();
		const labelFn = view.graph3D.nodeLabel.mock.calls[0][0];
		const out = labelFn({ basename: xss, cardCount: 2 });
		expect(out).not.toContain('<img');
		expect(out).toContain('&lt;img src=x onerror=&quot;alert(1)&quot;&gt;');
	});

	it('escapes titles and ids in GlobalGraphView card 3D nodeLabel', () => {
		const view = globalView(GlobalGraphView);
		view.renderCard3D();
		const labelFn = view.graph3D.nodeLabel.mock.calls[0][0];
		const out = labelFn({ id: '<svg onload=1>', title: xss });
		expect(out).not.toContain('<img');
		expect(out).not.toContain('<svg');
		expect(out).toContain('&lt;svg onload=1&gt;');
	});
});
