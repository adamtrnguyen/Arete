import { createArrowMarkerId, observeElementResize } from '@/presentation/graph/GraphHelpers';

describe('GraphHelpers', () => {
	test('createArrowMarkerId returns distinct prefixed ids', () => {
		const a = createArrowMarkerId('arete-test-arrow');
		const b = createArrowMarkerId('arete-test-arrow');
		expect(a).toMatch(/^arete-test-arrow-\d+$/);
		expect(b).toMatch(/^arete-test-arrow-\d+$/);
		expect(a).not.toBe(b);
	});

	test('observeElementResize deduplicates identical rounded sizes and resets after 0x0', () => {
		let callback!: (entries: Array<{ contentRect: { width: number; height: number } }>) => void;
		const observe = jest.fn();
		const disconnect = jest.fn();
		const original = (globalThis as any).ResizeObserver;
		(globalThis as any).ResizeObserver = jest.fn((cb: typeof callback) => {
			callback = cb;
			return { observe, disconnect };
		});

		try {
			const el = document.createElement('div');
			const onResize = jest.fn();
			const onHide = jest.fn();
			const observer = observeElementResize(el, onResize, onHide);
			expect(observe).toHaveBeenCalledWith(el);

			callback([{ contentRect: { width: 400.2, height: 300.4 } }]);
			callback([{ contentRect: { width: 400.4, height: 300.1 } }]);
			expect(onResize).toHaveBeenCalledTimes(1);
			expect(onHide).not.toHaveBeenCalled();

			// Hidden pane (0x0) fires onHide once and resets lastSize so re-showing fires again.
			callback([{ contentRect: { width: 0, height: 0 } }]);
			callback([{ contentRect: { width: 0, height: 0 } }]);
			expect(onResize).toHaveBeenCalledTimes(1);
			expect(onHide).toHaveBeenCalledTimes(1);

			callback([{ contentRect: { width: 400, height: 300 } }]);
			expect(onResize).toHaveBeenCalledTimes(2);

			// Hiding a second time invokes onHide again.
			callback([{ contentRect: { width: 0, height: 300 } }]);
			expect(onHide).toHaveBeenCalledTimes(2);

			observer.disconnect();
			expect(disconnect).toHaveBeenCalledTimes(1);
		} finally {
			(globalThis as any).ResizeObserver = original;
		}
	});
});
