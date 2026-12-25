import { App, ExtraButtonComponent, Notice, setTooltip, TFile } from 'obsidian';
import { AnkiCardStats, difficultyOutOfTen, dueEpochSeconds, metricStates } from '@/domain/stats';
import { AretePluginSettings } from '@/domain/settings';
import { debugLog } from '@/domain/debugLog';
import { StatsService } from '@application/services/StatsService';
import { flagClass } from '@/presentation/cardStateClass';
import { CardStatsModal } from '@/presentation/modals/CardStatsModal';
import { CardData, CardEditorViewMode } from '@/presentation/views/yamlEditor/cardEditorHelpers';

export interface CardToolbarContext {
	app: App;
	activeFile: TFile | null;
	card: CardData | undefined;
	viewMode: CardEditorViewMode;
	settings: AretePluginSettings;
	statsService: StatsService;
	onScrollToCard: () => void;
	onOpenInAnki: () => void;
	onOpenLocalGraph: () => void;
	onSelectMode: (mode: CardEditorViewMode) => void;
}

/** An icon button in the card toolbar: Obsidian's extra-button, with a native tooltip. */
function addToolbarButton(
	group: HTMLElement,
	icon: string,
	tooltip: string,
	onClick: () => void,
	state: { active?: boolean; disabled?: boolean } = {},
): void {
	const button = new ExtraButtonComponent(group)
		.setIcon(icon)
		.setTooltip(tooltip)
		.onClick(onClick);
	button.extraSettingsEl.addClass('arete-toolbar-btn');
	button.extraSettingsEl.toggleClass('is-active', !!state.active);
	button.extraSettingsEl.toggleClass('is-disabled', !!state.disabled);
}

/** A small stat badge; its explanation is a native tooltip. */
function addBadge(parent: HTMLElement, cls: string, text: string, tooltip?: string): void {
	const badge = parent.createDiv({ cls, text });
	if (tooltip) setTooltip(badge, tooltip);
}

function renderDueBadge(statsContainer: HTMLElement, due: number): void {
	const dueEpoch = dueEpochSeconds(due);
	if (dueEpoch === null) return;
	const dueDate = new Date(dueEpoch * 1000);
	const diffDays = Math.ceil((dueDate.getTime() - Date.now()) / (1000 * 60 * 60 * 24));
	const dueText =
		diffDays < 0 ? `${Math.abs(diffDays)}d ago` : diffDays === 0 ? 'Today' : `${diffDays}d`;
	addBadge(
		statsContainer,
		'arete-stat-badge mod-muted',
		dueText,
		`Due: ${dueDate.toLocaleDateString()}`,
	);
}

function renderToolbarStatBadges(
	leftGroup: HTMLElement,
	stats: AnkiCardStats,
	settings: CardToolbarContext['settings'],
): void {
	const statsContainer = leftGroup.createDiv({ cls: 'arete-toolbar-stats' });
	const states = metricStates(stats, settings);

	if (settings.stats_algorithm === 'fsrs') {
		if (stats.difficulty != null) {
			const scaled = difficultyOutOfTen(stats.difficulty).toFixed(1);
			addBadge(
				statsContainer,
				`arete-stat-badge ${flagClass(states.difficulty) ?? 'mod-success'}`,
				`D: ${scaled}`,
				`FSRS difficulty: ${scaled}/10`,
			);
		} else {
			addBadge(
				statsContainer,
				'arete-stat-badge mod-muted',
				'D: ?',
				'FSRS difficulty not available',
			);
		}
	} else if (stats.ease != null && stats.ease > 0) {
		const ease = Math.round(stats.ease / 10);
		const easeFlag = flagClass(states.ease);
		addBadge(
			statsContainer,
			easeFlag ? `arete-stat-badge ${easeFlag}` : 'arete-stat-badge',
			`E: ${ease}%`,
			`SM-2 ease: ${ease}%`,
		);
	} else {
		addBadge(statsContainer, 'arete-stat-badge mod-muted', 'E: ?', 'SM-2 ease not available');
	}

	if (stats.lapses > 0) {
		const lapseFlag = flagClass(states.lapses);
		addBadge(
			statsContainer,
			lapseFlag ? `arete-stat-badge ${lapseFlag}` : 'arete-stat-badge',
			`${stats.lapses}L`,
			`Lapses: ${stats.lapses}`,
		);
	}
	renderDueBadge(statsContainer, stats.due);
}

function renderLeftBadges(
	leftGroup: HTMLElement,
	ctx: CardToolbarContext,
	cid: number | undefined,
	nid: number | undefined,
): void {
	const { activeFile } = ctx;
	if (!activeFile) return;
	if (!cid && !nid) {
		addBadge(
			leftGroup,
			'arete-stat-badge mod-muted',
			'Unsynced',
			'Card not yet synced to Anki',
		);
		return;
	}
	const cache = ctx.statsService.getCache().concepts[activeFile.path];
	const stats = (cid && cache?.cardStats?.[cid]) || (nid && cache?.cardStats?.[nid]) || null;
	if (stats) {
		renderToolbarStatBadges(leftGroup, stats, ctx.settings);
	} else {
		leftGroup.createDiv({ cls: 'arete-stat-badge mod-muted', text: 'No data' });
	}
}

function openCardStatsModal(
	ctx: CardToolbarContext,
	cid: number | undefined,
	nid: number | undefined,
): void {
	if (!cid && !nid) {
		new Notice('Card not synced to Anki yet (no NID).');
		return;
	}
	debugLog('[Arete] Opening stats modal for card:', cid ?? nid);
	if (!ctx.activeFile) return;
	const conceptStats = ctx.statsService.getCache().concepts[ctx.activeFile.path];
	if (!conceptStats) {
		new Notice('No stats synced for this file yet.');
		return;
	}
	const cardStats =
		(cid && conceptStats.cardStats?.[cid]) || (nid && conceptStats.cardStats?.[nid]);
	if (cardStats) {
		new CardStatsModal(ctx.app, cardStats, ctx.settings).open();
	} else {
		new Notice('No stats data available for this specific card.');
	}
}

export function renderCardToolbar(container: HTMLElement, ctx: CardToolbarContext): void {
	container.empty();

	const leftGroup = container.createDiv({ cls: 'arete-toolbar-group' });
	const cid = ctx.card?.['anki']?.['cid'];
	const nid = ctx.card?.['anki']?.['nid'];
	renderLeftBadges(leftGroup, ctx, cid, nid);

	const centerGroup = container.createDiv({ cls: 'arete-toolbar-group' });
	addToolbarButton(centerGroup, 'file-text', 'Go to YAML in note', ctx.onScrollToCard);
	addToolbarButton(centerGroup, 'external-link', 'Open in Anki', ctx.onOpenInAnki);
	addToolbarButton(
		centerGroup,
		'bar-chart-2',
		cid || nid ? 'View card stats' : 'Card not synced (no NID)',
		() => openCardStatsModal(ctx, cid, nid),
		{ disabled: !cid && !nid },
	);
	addToolbarButton(centerGroup, 'share-2', 'Open local graph', ctx.onOpenLocalGraph);

	const rightGroup = container.createDiv({ cls: 'arete-toolbar-group' });
	const modes: Array<[CardEditorViewMode, string, string]> = [
		[CardEditorViewMode.Fields, 'edit-3', 'Card edit mode'],
		[CardEditorViewMode.Source, 'code', 'Source mode'],
		[CardEditorViewMode.Preview, 'eye', 'Preview mode'],
	];
	for (const [mode, icon, tooltip] of modes) {
		addToolbarButton(rightGroup, icon, tooltip, () => ctx.onSelectMode(mode), {
			active: ctx.viewMode === mode,
		});
	}
}
