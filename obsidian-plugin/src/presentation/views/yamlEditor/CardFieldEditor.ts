import { isReservedCardKey } from '@/domain/cardKeys';
import { formatYamlScalar, normalizeDepRefs } from '@/domain/frontmatter';
import { CardData, fitTextareas } from '@/presentation/views/yamlEditor/cardEditorHelpers';

export interface CardFieldEditorContext {
	card: CardData | undefined;
	modelName: string;
	onFieldChanged: () => void;
	renderDependencySection: (
		label: string,
		initialValues: string[],
		onChange: (newValues: string[]) => void,
	) => void;
}

export function renderCardFieldEditor(
	container: HTMLElement,
	ctx: CardFieldEditorContext,
): number | null {
	container.empty();

	const { card } = ctx;
	if (!card || typeof card !== 'object') return null;

	container.createDiv({
		cls: 'arete-field-model-badge',
		text: ctx.modelName,
	});

	// Read existing dependencies without mutating the card object on view.
	// Accept both list and scalar forms (`requires: Algebra`), matching Python.
	const existingDeps =
		card.deps && typeof card.deps === 'object' && !Array.isArray(card.deps)
			? (card.deps as { requires?: unknown; related?: unknown })
			: null;
	const requires = normalizeDepRefs(existingDeps?.requires);
	const related = normalizeDepRefs(existingDeps?.related);

	// Render generic scalar content fields (including Date values formatted as ISO strings)
	const inputs: HTMLTextAreaElement[] = [];
	Object.entries(card).forEach(([key, value]) => {
		if (isReservedCardKey(key)) return;
		const formatted = value === null || value === undefined ? '' : formatYamlScalar(value);
		if (formatted === null) return;

		const group = container.createDiv({ cls: 'arete-field-group' });
		group.createEl('label', { cls: 'arete-field-label', text: key });

		const input = group.createEl('textarea', {
			cls: 'arete-field-input',
			text: formatted,
		});
		if (input) inputs.push(input);

		input?.addEventListener('input', () => {
			card[key] = input.value;
			fitTextareas([input]);
			ctx.onFieldChanged();
		});
	});
	const fitTimer =
		inputs.length > 0
			? window.setTimeout(() => {
					const connected = inputs.filter(
						(el) => (el as { isConnected?: boolean }).isConnected !== false,
					);
					if (connected.length > 0) fitTextareas(connected);
				}, 0)
			: null;

	const updateDeps = (depKey: 'requires' | 'related', newDeps: string[]) => {
		const current =
			card.deps && typeof card.deps === 'object' && !Array.isArray(card.deps)
				? (card.deps as Record<string, unknown>)
				: {};
		card.deps = { ...current, [depKey]: newDeps };
		ctx.onFieldChanged();
	};

	ctx.renderDependencySection('requires', requires, (newDeps) => {
		updateDeps('requires', newDeps);
	});

	ctx.renderDependencySection('related', related, (newDeps) => {
		updateDeps('related', newDeps);
	});

	return fitTimer;
}
