"""Prune: delete the Anki notes and decks Arete made that the vault no longer claims.

Four rules keep this from touching anything else:

1. Ownership. Only a note carrying an Arete id tag (`domain/ownership.py`) can be an
   orphan. A note without one was made by hand or by another tool and is never deleted,
   whatever deck it is in. Notes with a card under Default are never deleted either.
2. Decks. A deck is deleted only if it is not Default, not a vault deck or a parent of
   one, holds at least one note, every note in it (subdecks included) is an Arete
   orphan, and every subdeck is deletable by the same rule. An empty deck is left alone:
   Anki records no creator for a deck, so there is no way to tell that Arete made it.
   It is listed in the report as "empty, not deleted".
3. Confirmation. Nothing is deleted unless the caller confirmed (`--yes`) or a person
   typed "yes" at a terminal prompt, or confirmed an exact preview digest.
   Off a terminal (an agent, a script) the prompt is
   never shown: the run returns the preview.
4. Claims. A note is an orphan only if the vault claims it neither by its note id nor by
   its Arete id: a note carrying an id some vault card declares is kept, ids compared
   ignoring case as the sync compares them. A run in which any card or file failed
   deletes nothing, confirmed or not: a failed card may be the only claim on its note, so
   the claims are incomplete. Prune then lists what it would delete and says why not.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sys
from collections.abc import Callable, Collection
from dataclasses import asdict, dataclass, field
from typing import Literal

from arete.application.config import AppConfig
from arete.application.utils.logging import RunRecorder
from arete.domain.interfaces import PrunePort
from arete.domain.models import deck_parents
from arete.domain.ownership import is_arete_id
from arete.domain.reconciliation import allow_prune, orphan

PruneStatus = Literal[
    "clean",  # nothing to delete
    "deleted",  # confirmed and done
    "failed",  # confirmed, but Anki refused a delete
    "unconfirmed",  # preview only: no confirmation and no terminal to ask on
    "aborted",  # a person answered something other than "yes"
    "dry_run",  # preview only: --dry-run
    "skipped",  # the run did not cover the whole vault
    "refused",  # a vault file could not be read, so orphans cannot be told apart
    "withheld",  # preview only: a card or file failed this run, so the claims are incomplete
]

# Shown a preview, return True to delete. Called only when stdin is a terminal.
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
    decks: list[str] = field(default_factory=list)  # deleted, or that would be
    notes: list[OrphanNote] = field(default_factory=list)  # deleted, or that would be
    empty_decks_not_deleted: list[str] = field(default_factory=list)
    decks_kept: list[str] = field(default_factory=list)  # hold a note prune may not delete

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
        targets = [sorted((n.nid, n.arete_id, n.deck) for n in self.notes), sorted(self.decks)]
        return hashlib.sha256(json.dumps(targets).encode()).hexdigest()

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


def _claimed(
    all_nids: list[int], tags: dict[int, list[str]], valid_nids: set[str], declared: set[str]
) -> set[int]:
    """The notes the vault claims: by note id, or by an Arete id tag a card declares."""
    return {
        nid
        for nid in all_nids
        if str(nid) in valid_nids
        or any(is_arete_id(t) and t.casefold() in declared for t in tags.get(nid, []))
    }


def _arete_orphans(
    all_nids: list[int], tags: dict[int, list[str]], claimed: set[int], default_nids: set[int]
) -> dict[int, str]:
    """{nid: arete_id} for each note Arete owns that the vault no longer claims."""
    orphans: dict[int, str] = {}
    for nid in all_nids:
        owner = next((t for t in tags.get(nid, []) if is_arete_id(t)), None)
        if orphan(owner is not None, nid in claimed, nid in default_nids):
            assert owner is not None
            orphans[nid] = owner
    return orphans


def _decide_decks(
    report: PruneReport,
    notes_by_deck: dict[str, set[int]],
    orphans: set[int],
    protected: set[str],
    claimed_nids: set[int],
    logger: logging.Logger,
) -> None:
    """Fill report.decks, .empty_decks_not_deleted and .decks_kept."""
    candidates = list(notes_by_deck)
    protected_folded = {d.casefold() for d in protected}
    deletable: set[str] = set()
    deletable_folded: set[str] = set()
    # Deepest first, so a deck is decided after all of its subdecks.
    for d in sorted(candidates, key=lambda name: name.count("::"), reverse=True):
        d_folded = d.casefold()
        if d_folded in protected_folded:
            continue
        notes = notes_by_deck[d]
        if not notes:
            report.empty_decks_not_deleted.append(d)
            continue
        claimed = [n for n in notes if n in claimed_nids]
        if claimed:
            logger.warning(
                f"[prune] keeping deck {d!r}: it holds {len(claimed)} note(s) the vault "
                "still claims. Run 'arete sync --force' to move them back."
            )
        prefix = d_folded + "::"
        subdecks = [c for c in candidates if c.casefold().startswith(prefix)]
        if notes <= orphans and all(c.casefold() in deletable_folded for c in subdecks):
            deletable.add(d)
            deletable_folded.add(d_folded)
        else:
            report.decks_kept.append(d)

    # Delete the top of each deletable subtree; Anki removes the subdecks with it.
    report.decks = sorted(
        d for d in deletable if not any(p.casefold() in deletable_folded for p in deck_parents(d))
    )
    report.empty_decks_not_deleted.sort()
    report.decks_kept.sort()


async def plan_prune(
    bridge: PrunePort,
    valid_nids: set[str],
    declared_ids: Collection[str],
    valid_decks: set[str],
    logger: logging.Logger,
) -> PruneReport:
    """Work out what prune would delete. Reads Anki; changes nothing.

    `valid_nids` are the note ids the vault holds, `declared_ids` the Arete ids its cards
    declare: a note claimed by either is not an orphan. Filtered decks (such as
    `Arete::Queue`) are views, never regular home decks, and are never deleted.
    """
    anki_decks = await bridge.get_deck_names()
    filtered_decks = await bridge.get_filtered_deck_names()
    filtered_folded = {d.casefold() for d in filtered_decks}
    candidates = [
        d for d in anki_decks if not _is_default(d) and d.casefold() not in filtered_folded
    ]
    if not candidates:
        return PruneReport("clean", "No non-default decks found.")

    protected = set(valid_decks)
    for d in valid_decks:
        protected.update(deck_parents(d))
    for d in filtered_decks:
        protected.update(deck_parents(d))

    default_nids: set[int] = set()
    if any(_is_default(d) for d in anki_decks):
        default_nids = await bridge.get_notes_in_deck("Default")

    # A deck search includes subdecks, so each deck's notes cover its whole subtree.
    notes_by_deck = {d: await bridge.get_notes_in_deck(d) for d in candidates}
    all_nids = sorted(set().union(*notes_by_deck.values()))
    tags = await bridge.get_note_tags(all_nids) if all_nids else {}
    claimed = _claimed(all_nids, tags, valid_nids, {i.casefold() for i in declared_ids})
    orphans = _arete_orphans(all_nids, tags, claimed, default_nids)

    report = PruneReport("clean")
    _decide_decks(report, notes_by_deck, set(orphans), protected, claimed, logger)

    def deck_of(nid: int) -> str:
        return max((d for d, ns in notes_by_deck.items() if nid in ns), key=len)

    report.notes = [OrphanNote(nid, orphans[nid], deck_of(nid)) for nid in sorted(orphans)]
    return report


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
        # Delete only decks that are empty now. A note added since the plan was made
        # (or one Anki refused to delete) keeps its deck.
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
    """Plan the prune, then delete only if confirmed. See the module docstring.

    `declared_ids` are the Arete ids the vault's cards declare; `recorder` holds the run's
    note ids, decks and errors.
    """
    if config.root_input != config.vault_root:
        msg = "Pruning requires running on the entire vault root to ensure safety."
        logger.warning(f"[prune] SKIPPED: {msg}")
        return PruneReport("skipped", msg)

    logger.info("[prune] analyzing vault vs anki state...")
    valid_nids = {str(n) for n in recorder.inventory_nids}
    valid_decks = set(recorder.inventory_decks)
    report = await plan_prune(bridge, valid_nids, declared_ids, valid_decks, logger)

    if not report.deletes_anything:
        report.status = "clean"
        report.message = report.message or "No orphans found."
        logger.info(f"[prune] Clean. {report.message}")
        return report

    _log_preview(report, len(valid_nids), len(valid_decks), logger)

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

        confirmed = True

    same_plan = confirmed is True or confirmed == report.digest()
    if not allow_prune(bool(recorder.errors), config.dry_run, bool(confirmed), same_plan):
        report.status = "aborted"
        report.message = "Prune preview changed. Review the new list before confirming."
        return report
    return await _delete(report, bridge, logger)
