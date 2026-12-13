"""Prune: delete the Anki notes and decks Arete made that the vault no longer claims.

All orphan detection, deck-subtree deletability, consent digest, and permission rules live
purely in `arete.domain.planner.plan_prune_pure`. This module fetches Anki state, prompts
or logs previews, and executes authorized deletions through `PrunePort`.
"""

from __future__ import annotations

import logging
import sys
from collections.abc import Callable, Collection
from dataclasses import asdict, dataclass, field
from typing import Literal

from arete.application.config import AppConfig
from arete.application.utils.logging import RunRecorder
from arete.domain.interfaces import PrunePort
from arete.domain.planner import PruneSnapshot, plan_prune_pure, prune_digest

PruneStatus = Literal[
    "clean",
    "deleted",
    "failed",
    "unconfirmed",
    "aborted",
    "dry_run",
    "skipped",
    "refused",
    "withheld",
]

PruneConfirm = Callable[["PruneReport"], bool]


@dataclass
class OrphanNote:
    nid: int
    arete_id: str
    deck: str


@dataclass
class PruneReport:
    status: PruneStatus
    message: str = ""
    decks: list[str] = field(default_factory=list)
    notes: list[OrphanNote] = field(default_factory=list)
    empty_decks_not_deleted: list[str] = field(default_factory=list)
    decks_kept: list[str] = field(default_factory=list)

    @property
    def deletes_anything(self) -> bool:
        return bool(self.decks or self.notes)

    def summary(self) -> str:
        """The outcome in a few words, for the sync's summary line."""
        listed = f"{len(self.notes)} notes and {len(self.decks)} decks"
        return {
            "clean": "nothing to delete",
            "deleted": f"deleted {listed}",
            "failed": f"failed: {self.message}",
            "unconfirmed": f"not confirmed, deleted nothing ({listed} listed)",
            "aborted": "aborted at the prompt, deleted nothing",
            "dry_run": f"dry run, would delete {listed}",
            "skipped": "skipped, the run did not cover the whole vault",
            "refused": "refused, a vault file could not be read",
            "withheld": f"withheld, the run had errors; deleted nothing ({listed} listed)",
        }[self.status]

    def digest(self) -> str:
        """Bind cross-process consent to the displayed note identities and deck names."""
        return prune_digest([(n.nid, n.arete_id, n.deck) for n in self.notes], self.decks)

    def to_dict(self) -> dict:
        out = asdict(self)
        if self.status == "unconfirmed":
            out["plan_digest"] = self.digest()
        out["deck_count"] = len(self.decks)
        out["note_count"] = len(self.notes)
        return out


def _is_default(deck: str) -> bool:
    folded = deck.casefold()
    return folded == "default" or folded.startswith("default::")


async def _fetch_prune_snapshot(
    bridge: PrunePort,
    valid_nids: set[str],
    declared_ids: Collection[str],
    valid_decks: set[str],
) -> PruneSnapshot | None:
    anki_decks = await bridge.get_deck_names()
    filtered_decks = await bridge.get_filtered_deck_names()
    filtered_folded = {d.casefold() for d in filtered_decks}
    candidates = [
        d for d in anki_decks if not _is_default(d) and d.casefold() not in filtered_folded
    ]
    if not candidates:
        return None
    default_nids: set[int] = set()
    if any(_is_default(d) for d in anki_decks):
        default_nids = await bridge.get_notes_in_deck("Default")
    notes_by_deck = {d: frozenset(await bridge.get_notes_in_deck(d)) for d in candidates}
    all_nids = sorted(set().union(*notes_by_deck.values()))
    raw_tags = await bridge.get_note_tags(all_nids) if all_nids else {}
    return PruneSnapshot(
        anki_decks=frozenset(anki_decks),
        filtered_decks=frozenset(filtered_decks),
        default_nids=frozenset(default_nids),
        notes_by_deck=notes_by_deck,
        note_tags={nid: tuple(tags) for nid, tags in raw_tags.items()},
        vault_nids=frozenset(valid_nids),
        vault_arete_ids=frozenset(declared_ids),
        vault_decks=frozenset(valid_decks),
    )


async def plan_prune(
    bridge: PrunePort,
    valid_nids: set[str],
    declared_ids: Collection[str],
    valid_decks: set[str],
    logger: logging.Logger,
) -> PruneReport:
    """Work out what prune would delete. Reads Anki; changes nothing."""
    snap = await _fetch_prune_snapshot(bridge, valid_nids, declared_ids, valid_decks)
    if snap is None:
        return PruneReport("clean", "No non-default decks found.")
    plan = plan_prune_pure(snap)
    for deck, count in plan.claimed_in_kept_decks:
        logger.warning(
            f"[prune] keeping deck {deck!r}: it holds {count} note(s) the vault "
            "still claims. Run 'arete sync --force' to move them back."
        )
    return PruneReport(
        status="clean",
        decks=list(plan.decks),
        notes=[OrphanNote(nid, aid, deck) for nid, aid, deck in plan.orphan_notes],
        empty_decks_not_deleted=list(plan.empty_decks_not_deleted),
        decks_kept=list(plan.decks_kept),
    )


def _log_preview(report: PruneReport, valid_nids: int, valid_decks: int, log: logging.Logger):
    log.warning("\n" + "=" * 40)
    log.warning("PRUNE SUMMARY")
    log.info(f"Valid NIDs found in vault: {valid_nids}")
    log.info(f"Valid Decks found in vault: {valid_decks}")
    log.warning("-" * 20)
    log.warning(f"Arete decks to DELETE: {len(report.decks)} (each holds only Arete orphans)")
    for d in report.decks:
        log.warning(f"  - [DECK] {d}")
    log.warning(f"Arete orphan notes to DELETE: {len(report.notes)}")
    for n in report.notes[:20]:
        log.warning(f"  - [NOTE] {n.arete_id} (nid {n.nid}) in {n.deck}")
    if len(report.notes) > 20:
        log.warning(f"  ... and {len(report.notes) - 20} more")
    if report.empty_decks_not_deleted:
        log.info(
            f"Empty decks, not deleted ({len(report.empty_decks_not_deleted)}): "
            + ", ".join(report.empty_decks_not_deleted)
        )
    if report.decks_kept:
        log.info(f"Decks kept, they hold notes prune may not delete ({len(report.decks_kept)}).")


async def _delete(report: PruneReport, bridge: PrunePort, logger: logging.Logger) -> PruneReport:
    if report.notes:
        logger.info(f"[prune] Deleting {len(report.notes)} notes...")
        try:
            deleted = await bridge.delete_notes([n.nid for n in report.notes])
        except Exception as e:
            logger.error(f"[prune] Failed to delete notes: {e}")
            report.status = "failed"
            report.message = f"Failed to delete notes: {e}. No deck was deleted."
            return report
        if not deleted:
            logger.error("[prune] Anki refused to delete notes.")
            report.status = "failed"
            report.message = "Anki refused to delete notes. No deck was deleted."
            return report

    if report.decks:
        empty = [d for d in report.decks if not await bridge.get_notes_in_deck(d)]
        for d in sorted(set(report.decks) - set(empty)):
            logger.warning(f"[prune] keeping deck {d!r}: it is not empty after the notes went.")
        report.decks = empty
        if empty:
            logger.info(f"[prune] Deleting {len(empty)} decks...")
            try:
                deleted = await bridge.delete_decks(empty)
            except Exception as e:
                logger.error(f"[prune] Failed to delete decks: {e}")
                report.status = "failed"
                report.message = f"Failed to delete decks: {e}"
                return report
            if not deleted:
                logger.error("[prune] Anki refused to delete decks.")
                report.status = "failed"
                report.message = "Anki refused to delete decks."
                return report

    report.status = "deleted"
    report.message = f"Deleted {len(report.notes)} notes and {len(report.decks)} decks."
    logger.info("[prune] Pruning complete.")
    return report


def _authorize_prune(
    *,
    snap: PruneSnapshot,
    plan_authorized: bool,
    report: PruneReport,
    config: AppConfig,
    recorder: RunRecorder,
    confirmed: bool | str,
    prompt: PruneConfirm | None,
    logger: logging.Logger,
) -> PruneReport | None:
    """Return an early non-deleting report if prune is blocked, or None when authorized."""
    if recorder.errors:
        files = sorted({e.file for e in recorder.errors})
        report.status = "withheld"
        report.message = (
            f"Nothing was deleted: {len(recorder.errors)} error(s) this run, in "
            f"{', '.join(files)}. A card that failed may be the only claim on its note, so "
            "prune deletes only after a run without errors. Fix them and prune again."
        )
        logger.warning(f"[prune] {report.message}")
        return report

    if config.dry_run:
        report.status = "dry_run"
        report.message = "Dry run: nothing was deleted."
        logger.warning("[prune] DRY RUN: Destructive actions skipped.")
        return report

    if confirmed is False:
        if prompt is None or not sys.stdin.isatty():
            report.status = "unconfirmed"
            report.message = (
                "Prune not confirmed, so nothing was deleted. Review the notes and decks "
                "listed, then confirm with --yes."
            )
            logger.warning(f"[prune] {report.message}")
            return report
        if not prompt(report):
            report.status = "aborted"
            report.message = "Aborted at the prompt: nothing was deleted."
            logger.info("[prune] Aborted by user.")
            return report
        plan_authorized = plan_prune_pure(
            snap, complete=True, has_errors=False, dry_run=False, confirmed=True
        ).authorized

    if not plan_authorized:
        report.status = "aborted"
        report.message = "Prune preview changed. Review the new list before confirming."
        return report
    return None


async def prune_orphans(
    config: AppConfig,
    recorder: RunRecorder,
    bridge: PrunePort,
    logger: logging.Logger,
    *,
    declared_ids: Collection[str],
    confirmed: bool | str = False,
    prompt: PruneConfirm | None = None,
) -> PruneReport:
    """Plan the prune via `plan_prune_pure`, then delete only if authorized."""
    if config.root_input != config.vault_root:
        msg = "Pruning requires running on the entire vault root to ensure safety."
        logger.warning(f"[prune] SKIPPED: {msg}")
        return PruneReport("skipped", msg)

    logger.info("[prune] analyzing vault vs anki state...")
    valid_nids = {str(n) for n in recorder.inventory_nids}
    valid_decks = set(recorder.inventory_decks)
    snap = await _fetch_prune_snapshot(bridge, valid_nids, declared_ids, valid_decks)
    if snap is None:
        return PruneReport("clean", "No non-default decks found.")

    plan = plan_prune_pure(
        snap,
        complete=True,
        has_errors=bool(recorder.errors),
        dry_run=config.dry_run,
        confirmed=confirmed,
    )
    for deck, count in plan.claimed_in_kept_decks:
        logger.warning(
            f"[prune] keeping deck {deck!r}: it holds {count} note(s) the vault "
            "still claims. Run 'arete sync --force' to move them back."
        )
    report = PruneReport(
        status="clean",
        decks=list(plan.decks),
        notes=[OrphanNote(nid, aid, deck) for nid, aid, deck in plan.orphan_notes],
        empty_decks_not_deleted=list(plan.empty_decks_not_deleted),
        decks_kept=list(plan.decks_kept),
    )
    if not report.deletes_anything:
        report.message = "No orphans found."
        logger.info(f"[prune] Clean. {report.message}")
        return report

    _log_preview(report, len(valid_nids), len(valid_decks), logger)
    blocked = _authorize_prune(
        snap=snap,
        plan_authorized=plan.authorized,
        report=report,
        config=config,
        recorder=recorder,
        confirmed=confirmed,
        prompt=prompt,
        logger=logger,
    )
    if blocked is not None:
        return blocked
    return await _delete(report, bridge, logger)
