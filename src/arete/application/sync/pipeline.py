"""Sync pipeline: snapshot -> assign IDs -> parse once -> batched sync -> writeback -> prune."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from arete.application.config import AppConfig
from arete.application.sync.note_sync import NoteSync, VaultClaims
from arete.application.sync.parser import MarkdownParser
from arete.application.sync.prune import PruneConfirm, PruneReport, prune_orphans
from arete.application.sync.vault_service import VaultService, card_needs_id_write
from arete.application.utils.common import sanitize
from arete.application.utils.logging import RunRecorder
from arete.application.utils.media import FilenameIndex
from arete.application.utils.text import card_content_hash
from arete.domain.constants import CONSUMER_BATCH_SIZE
from arete.domain.identity import first_field_key
from arete.domain.interfaces import ContentCache, SyncBackend
from arete.domain.models import AddonOutdated, UpdateItem, WorkItem
from arete.domain.ownership import group_duplicate_ids
from arete.domain.planner import NidClaim

ProgressAdvance = Callable[[int, int, int], None]
ProgressTracker = Callable[[int], AbstractContextManager[ProgressAdvance]]


def _stock_first_field(fields: dict[str, str], model: str) -> str | None:
    """First-field HTML for stock `Basic`/`Cloze` notes, or None for custom note types."""
    mlow = model.lower()
    if mlow not in ("basic", "cloze"):
        return None
    wanted = "front" if mlow == "basic" else "text"
    for k, v in fields.items():
        if k.casefold() == wanted:
            return v
    return ""


def _record_card_claim(
    card: Any,
    parser: MarkdownParser,
    owners: dict[int, set[str | None]],
    ids: set[str],
) -> None:
    """Record one frontmatter card's declared Arete ID and `anki.nid` ownership."""
    card_id = parser.declared_id(card)
    key = card_id.casefold() if card_id else None
    if key:
        ids.add(key)
    raw = parser.extract_raw_nid(card) if isinstance(card, dict) else None
    if raw and raw.isdigit():
        owners.setdefault(int(raw), set()).add(key)


def _collect_frontmatter_claims(
    compatible: list[tuple[Path, dict[str, Any], bool]], parser: MarkdownParser
) -> tuple[dict[int, frozenset[str | None]], frozenset[str]]:
    """Collect declared nid owners and casefolded Arete IDs across all scanned frontmatter."""
    owners: dict[int, set[str | None]] = {}
    ids: set[str] = set()
    for _path, meta, _fresh in compatible:
        for card in meta.get("cards") or []:
            _record_card_claim(card, parser, owners, ids)
    return {nid: frozenset(o) for nid, o in owners.items()}, frozenset(ids)


def _collect_nid_fronts(
    parsed_items: Sequence[WorkItem], parser: MarkdownParser
) -> tuple[
    dict[tuple[str, str, str], tuple[tuple[str, int, Path, int], ...]],
    tuple[NidClaim, ...],
]:
    """Pre-reserve stock-model front slots and defer custom models until `NoteTypeInfo` loads."""
    nid_fronts: dict[tuple[str, str, str], list[tuple[str, int, Path, int]]] = {}
    nid_claims: list[NidClaim] = []
    for item in parsed_items:
        raw = (item.note.nid or "").strip()
        if not (raw and raw.isdigit()) or raw in parser.contested_nids:
            continue
        label = f"{item.source_file.name} #{item.source_index}"
        nid_int = int(raw)
        stock_first = _stock_first_field(item.note.fields, item.note.model)
        if stock_first is None:
            nid_claims.append(
                NidClaim(
                    label=label,
                    nid=nid_int,
                    path=item.source_file,
                    index=item.source_index,
                    model=item.note.model,
                    deck=item.note.deck,
                    fields=dict(item.note.fields),
                )
            )
            continue
        fkey = first_field_key(stock_first)
        if fkey:
            slot = (item.note.model.casefold(), item.note.deck.casefold(), fkey)
            nid_fronts.setdefault(slot, []).append(
                (label, nid_int, item.source_file, item.source_index)
            )
    return {k: tuple(v) for k, v in nid_fronts.items()}, tuple(nid_claims)


def vault_claims(
    compatible: list[tuple[Path, dict[str, Any], bool]],
    parser: MarkdownParser,
    parsed_items: list[WorkItem] | None = None,
) -> VaultClaims:
    """Every nid, Arete id, and nid-bound front the scanned vault declares, for `NoteSync`.

    `nid_owners` and `arete_ids` come from all scanned frontmatter (including skipped cards)
    so prune never drops a claimed note. `nid_fronts` reads directly from already-parsed
    `WorkItem`s — never re-rendering Markdown a second time; custom models are deferred via
    `nid_claims` until Anki's `NoteTypeInfo` establishes field 0.
    """
    nid_owners, arete_ids = _collect_frontmatter_claims(compatible, parser)
    nid_fronts, nid_claims = _collect_nid_fronts(parsed_items or (), parser)
    return VaultClaims(nid_owners, arete_ids, nid_fronts, nid_claims)


def vault_models(compatible: list[tuple[Path, dict[str, Any], bool]]) -> set[str]:
    """The note types the scanned cards name: a card's own, else its file's, else Basic."""
    models: set[str] = set()
    for _path, meta, _fresh in compatible:
        default = sanitize(meta.get("model") or "Basic") or "Basic"
        for card in meta.get("cards") or []:
            if isinstance(card, dict):
                models.add(sanitize(card.get("model") or default) or default)
    return models


def _file_moved_source_lines(
    path: Path,
    ups: list[UpdateItem],
    vault_service: VaultService,
    parser: MarkdownParser,
) -> list[tuple[UpdateItem, int, str]]:
    """Return `(update, nid, new_source)` for cards in `path` whose line shifted."""
    lines = vault_service.card_lines(path)
    moved: list[tuple[UpdateItem, int, str]] = []
    for u in ups:
        assert u.note is not None
        old = u.note.fields.get("_obsidian_source")
        line = lines.get(u.source_index)
        nid = u.new_nid or u.note.nid
        if old is None or line is None or not (nid and nid.isdigit()):
            continue
        new = parser.source_field(path, line, u.note.arete_id or "")
        if new is not None and new != old:
            moved.append((u, int(nid), new))
    return moved


def _collect_moved_source_lines(
    written: set[Path],
    updates: list[UpdateItem],
    vault_service: VaultService,
    parser: MarkdownParser,
) -> list[tuple[UpdateItem, int, str]]:
    """Cards in rewritten files whose `_obsidian_source` line shifted after write-back."""
    by_file: dict[Path, list[UpdateItem]] = {}
    for u in updates:
        if u.ok and u.note and u.source_file in written:
            by_file.setdefault(u.source_file, []).append(u)
    moved: list[tuple[UpdateItem, int, str]] = []
    for path, ups in by_file.items():
        moved.extend(_file_moved_source_lines(path, ups, vault_service, parser))
    return moved


async def true_source_lines(
    written: set[Path],
    updates: list[UpdateItem],
    vault_service: VaultService,
    parser: MarkdownParser,
    note_sync: NoteSync,
    cache: ContentCache,
    logger: logging.Logger,
) -> set[Path]:
    """Point `_obsidian_source` at each card's line in the files the write-back rewrote."""
    moved = _collect_moved_source_lines(written, updates, vault_service, parser)
    if not moved:
        return set()
    errors = await note_sync.rewrite_fields(
        [(nid, u.note.model, {"_obsidian_source": new}) for u, nid, new in moved if u.note]
    )
    failed: set[Path] = set()
    rows: list[tuple[Path, int, str, str]] = []
    for u, nid, new in moved:
        assert u.note is not None
        if errors.get(nid) is not None:
            logger.warning(f"[source] {u.source_file.name} #{u.source_index}: {errors[nid]}")
            failed.add(u.source_file)
            continue
        u.note.fields["_obsidian_source"] = new
        if u.note.content_hash:
            u.note.content_hash = card_content_hash(
                u.note.model,
                u.note.deck,
                u.note.tags,
                u.note.fields,
                u.note.nid,
                u.note.cid,
            )
            rows.append(
                (u.source_file, u.source_index, u.note.content_hash, json.dumps(u.note.to_dict()))
            )
    if rows:
        try:
            cache.set_notes(rows)
        except Exception as e:
            logger.warning(f"[source] could not cache the corrected lines: {e}")
            failed |= {path for path, *_ in rows}
    return failed


@dataclass
class RunStats:
    total_generated: int
    total_imported: int
    total_errors: int
    prune: PruneReport | None = field(default=None)


def _record_id_write_problems(
    path: Path,
    meta: dict[str, Any],
    problems: list[tuple[str, str | None]],
    parser: MarkdownParser,
    logger: logging.Logger,
    recorder: RunRecorder,
    failed_files: set[Path],
    unwritten_ids: set[Path],
) -> None:
    """Record ID writeback failure for `path` while protecting its declared nids from prune."""
    logger.error(f"[id-error] {path}: {problems[0][0]}. Not syncing this file.")
    for msg, where in problems:
        recorder.add_error(path, msg, where)
    failed_files.add(path)
    unwritten_ids.add(path)
    recorder.add_inventory(
        [
            {"nid": nid, "deck": None}
            for c in meta.get("cards") or []
            if isinstance(c, dict) and (nid := parser.extract_raw_nid(c))
        ]
    )


def _assign_file_ids(
    path: Path,
    meta: dict[str, Any],
    is_fresh: bool,
    vault_service: VaultService,
    parser: MarkdownParser,
    config: AppConfig,
    logger: logging.Logger,
    recorder: RunRecorder,
    failed_files: set[Path],
    unwritten_ids: set[Path],
) -> tuple[tuple[Path, dict[str, Any], bool], int]:
    """Assign missing Arete IDs for one file; return `(updated_entry, assigned_count)`."""
    if not any(isinstance(c, dict) and not parser.declared_id(c) for c in meta.get("cards") or []):
        return (path, meta, is_fresh), 0
    try:
        assigned, new_meta, refused = vault_service.assign_ids(path, dry_run=config.dry_run)
        problems: list[tuple[str, str | None]] = [
            (f"could not write new Arete ids: {why}; the file is unchanged", f"#{i + 1}")
            for i, why in refused.items()
        ]
    except Exception as e:
        assigned, new_meta = 0, meta
        problems = [(f"could not write new Arete ids: {e}", None)]
    if problems:
        _record_id_write_problems(
            path, meta, problems, parser, logger, recorder, failed_files, unwritten_ids
        )
        return (path, meta, is_fresh), 0
    if assigned:
        verb = "would assign" if config.dry_run else "Assigned"
        logger.info(f"[id] {verb} {assigned} new IDs in {path.name}")
    return (path, new_meta, True), assigned


def _assign_missing_ids(
    compatible: list[tuple[Path, dict[str, Any], bool]],
    vault_service: VaultService,
    parser: MarkdownParser,
    config: AppConfig,
    logger: logging.Logger,
    recorder: RunRecorder,
    failed_files: set[Path],
) -> tuple[list[tuple[Path, dict[str, Any], bool]], set[Path]]:
    """Stage 1.5: assign Arete IDs to cards lacking one; refuse files that fail writeback."""
    ids_total = 0
    unwritten_ids: set[Path] = set()
    updated_compatible: list[tuple[Path, dict[str, Any], bool]] = []
    for path, meta, is_fresh in compatible:
        entry, assigned = _assign_file_ids(
            path,
            meta,
            is_fresh,
            vault_service,
            parser,
            config,
            logger,
            recorder,
            failed_files,
            unwritten_ids,
        )
        ids_total += assigned
        updated_compatible.append(entry)
    if ids_total > 0:
        logger.info(f"[id] Assigned {ids_total} new Arete IDs across vault")
    return updated_compatible, unwritten_ids


def _detect_contested_nids(
    compatible: list[tuple[Path, dict[str, Any], bool]],
    parser: MarkdownParser,
    recorder: RunRecorder,
    failed_files: set[Path],
) -> None:
    """Flag any `anki.nid` declared in more than one vault file."""
    claims: dict[str, list[tuple[Path, int]]] = {}
    for path, meta, _fresh in compatible:
        for idx, card in enumerate(meta.get("cards") or [], start=1):
            if isinstance(card, dict) and (nid := parser.extract_raw_nid(card)):
                claims.setdefault(nid, []).append((path, idx))
    contested = {nid: c for nid, c in claims.items() if len({p for p, _ in c}) > 1}
    parser.contested_nids = {
        nid: [f"{p.name} card#{i}" for p, i in c] for nid, c in contested.items()
    }
    for nid, c in contested.items():
        for p, i in c:
            failed_files.add(p)
            recorder.add_error(p, f"anki.nid {nid} is claimed by cards in several files", f"#{i}")


def _detect_duplicate_arete_ids(
    compatible: list[tuple[Path, dict[str, Any], bool]],
    parser: MarkdownParser,
    recorder: RunRecorder,
    failed_files: set[Path],
) -> None:
    """Flag any Arete ID declared by more than one card across the vault."""
    duplicated = group_duplicate_ids(
        ((path, idx), card_id)
        for path, meta, _fresh in compatible
        for idx, card in enumerate(meta.get("cards") or [], start=1)
        if (card_id := parser.declared_id(card))
    )
    parser.duplicate_ids = {
        key: [f"{p.name} card#{i}" for (p, i), _ in c] for key, c in duplicated.items()
    }
    for c in duplicated.values():
        for (p, i), card_id in c:
            failed_files.add(p)
            recorder.add_error(
                p,
                f"Arete id {card_id} is declared by {len(c)} cards; none is synced",
                f"#{i}",
            )


def _detect_vault_conflicts(
    compatible: list[tuple[Path, dict[str, Any], bool]],
    parser: MarkdownParser,
    recorder: RunRecorder,
    failed_files: set[Path],
) -> None:
    """Stages 1.6–1.7: flag cross-file contested nids and duplicate Arete IDs."""
    _detect_contested_nids(compatible, parser, recorder, failed_files)
    _detect_duplicate_arete_ids(compatible, parser, recorder, failed_files)


def _parse_vault_files(
    compatible: list[tuple[Path, dict[str, Any], bool]],
    unwritten_ids: set[Path],
    parser: MarkdownParser,
    cache: ContentCache,
    name_index: FilenameIndex,
    logger: logging.Logger,
    recorder: RunRecorder,
    failed_files: set[Path],
    unparsed_files: list[Path],
) -> list[WorkItem]:
    """Stage 2: parse and render every compatible file once into ordered `WorkItem`s."""
    items: list[WorkItem] = []
    for md_file, meta, is_fresh in compatible:
        if md_file in unwritten_ids:
            continue
        try:
            notes, skipped_indices, inventory = parser.parse_file(
                md_file, meta, cache, name_index, is_fresh
            )
            recorder.cards_generated += len(notes) + len(skipped_indices)
            recorder.add_inventory(inventory)
            for note in notes:
                items.append(
                    WorkItem(note=note, source_file=md_file, source_index=note.source_index)
                )
        except Exception as e:
            logger.error(f"[producer-error] {md_file}: {e}")
            recorder.add_error(md_file, str(e))
            unparsed_files.append(md_file)
            failed_files.add(md_file)
    return items


def _cache_row_for_synced(u: UpdateItem) -> tuple[Path, int, str, str] | None:
    """Update `u.note`'s nid/cid/hash and build its cache row, or None when uncacheable."""
    if not (u.note and u.note.content_hash):
        return None
    prev_nid, prev_cid = u.note.nid, u.note.cid
    u.note.nid = u.new_nid or u.note.nid
    u.note.cid = u.new_cid or u.note.cid
    ids_unchanged = (u.note.nid, u.note.cid) == (prev_nid, prev_cid)
    if u.note.from_cache and u.changed is False and ids_unchanged:
        return None
    if not ids_unchanged:
        u.note.content_hash = card_content_hash(
            u.note.model,
            u.note.deck,
            u.note.tags,
            u.note.fields,
            u.note.nid,
            u.note.cid,
        )
    return (u.source_file, u.source_index, u.note.content_hash, json.dumps(u.note.to_dict()))


def _record_batch_updates(
    batch_updates: list[UpdateItem],
    updates: list[UpdateItem],
    recorder: RunRecorder,
    failed_files: set[Path],
    cache: ContentCache,
    *,
    dry_run: bool,
) -> None:
    """Record one consumer batch's results into `updates`, `recorder`, and the hot cache."""
    synced_rows: list[tuple[Path, int, str, str]] = []
    for u in batch_updates:
        updates.append(u)
        if not u.ok:
            recorder.cards_failed += 1
            failed_files.add(u.source_file)
            recorder.add_error(u.source_file, f"Sync fail: {u.error}", f"#{u.source_index}")
            continue
        recorder.cards_synced += 1
        if u.new_nid:
            recorder.add_inventory([{"nid": u.new_nid, "deck": u.note.deck if u.note else None}])
        if not dry_run and (row := _cache_row_for_synced(u)) is not None:
            synced_rows.append(row)
    if synced_rows:
        cache.set_notes(synced_rows)


async def _sync_batches(
    work_items: list[WorkItem],
    note_sync: Any,
    recorder: RunRecorder,
    failed_files: set[Path],
    cache: ContentCache,
    logger: logging.Logger,
    *,
    dry_run: bool,
    progress_tracker: ProgressTracker | None = None,
) -> list[UpdateItem]:
    """Stage 3: sync parsed work items in deterministic `CONSUMER_BATCH_SIZE` chunks."""
    updates: list[UpdateItem] = []
    batches = [
        work_items[i : i + CONSUMER_BATCH_SIZE]
        for i in range(0, len(work_items), CONSUMER_BATCH_SIZE)
    ]

    async def _run_batch(batch: list[WorkItem]) -> None:
        await asyncio.sleep(0)
        try:
            batch_updates = await note_sync.sync_notes(batch)
            _record_batch_updates(
                batch_updates, updates, recorder, failed_files, cache, dry_run=dry_run
            )
        except AddonOutdated:
            raise
        except Exception as e:
            logger.error(f"[consumer-error] {e}")
            for wi in batch:
                failed_files.add(wi.source_file)
                recorder.add_error(
                    wi.source_file, f"Consumer batch crash: {e}", f"#{wi.source_index}"
                )

    if progress_tracker is None:
        for batch in batches:
            await _run_batch(batch)
        return updates

    with progress_tracker(len(batches)) as advance:
        for batch in batches:
            await _run_batch(batch)
            advance(recorder.cards_generated, recorder.cards_synced, recorder.cards_failed)
    return updates


def _index_compatible_cards(
    compatible: list[tuple[Path, dict[str, Any], bool]],
) -> dict[Path, tuple[list[Any], dict[str, Any]]]:
    """Map each file path to `(cards, cards_by_arete_id)` for fast write-back filtering."""
    by_path: dict[Path, tuple[list[Any], dict[str, Any]]] = {}
    for path, meta, _fresh in compatible:
        cards = meta.get("cards") if isinstance(meta, dict) else None
        if isinstance(cards, list):
            by_id = {
                cid: c
                for c in cards
                if isinstance(c, dict) and (cid := sanitize(c.get("id", "")).strip())
            }
            by_path[path] = (cards, by_id)
    return by_path


def _update_needs_writeback(
    u: UpdateItem, by_path: dict[Path, tuple[list[Any], dict[str, Any]]]
) -> bool:
    """True when `u` carries an id not yet reflected in the scanned frontmatter."""
    entry = by_path.get(u.source_file)
    if entry is None:
        return True
    cards, by_id = entry
    arete_id = u.note.arete_id if u.note else None
    if arete_id:
        card = by_id.get(arete_id)
    else:
        idx = u.source_index - 1
        card = cards[idx] if 0 <= idx < len(cards) else None
    return card is None or card_needs_id_write(card, u.new_nid, u.new_cid)


def _pending_id_updates(
    updates: list[UpdateItem], compatible: list[tuple[Path, dict[str, Any], bool]]
) -> list[UpdateItem]:
    """Updates whose card in the scanned frontmatter does not already hold `new_nid`/`new_cid`."""
    by_path = _index_compatible_cards(compatible)
    return [
        u
        for u in updates
        if u.ok and (u.new_nid or u.new_cid) and _update_needs_writeback(u, by_path)
    ]


async def _persist_writeback(
    updates: list[UpdateItem],
    compatible: list[tuple[Path, dict[str, Any], bool]],
    vault_service: VaultService,
    parser: MarkdownParser,
    note_sync: Any,
    cache: ContentCache,
    config: AppConfig,
    logger: logging.Logger,
    recorder: RunRecorder,
    failed_files: set[Path],
) -> None:
    """Stage 4: persist assigned NIDs/CIDs, refresh source lines, and record clean files."""
    written: set[Path] = set()
    pending = _pending_id_updates(updates, compatible)
    if pending:
        logger.info("[pipeline] Persisting NIDs/CIDs to frontmatter...")
        written = vault_service.apply_updates(pending, dry_run=config.dry_run)
        for path, index, why in vault_service.write_refused:
            failed_files.add(path)
            recorder.add_error(
                path,
                f"could not write its Anki ids: {why}; the file is unchanged",
                f"#{index}",
            )
        if not config.dry_run:
            failed_files |= await true_source_lines(
                written, updates, vault_service, parser, note_sync, cache, logger
            )

    if not config.dry_run:
        vault_service.record_synced(
            p
            for p, _meta, is_fresh in compatible
            if (is_fresh or p in written) and p not in failed_files
        )


async def _run_prune_stage(
    config: AppConfig,
    recorder: RunRecorder,
    anki_bridge: SyncBackend,
    unreadable: Sequence[tuple[Path, str]],
    unparsed_files: list[Path],
    scanned: VaultClaims,
    logger: logging.Logger,
    *,
    confirm_prune: bool | str,
    prompt: PruneConfirm | None,
) -> PruneReport | None:
    """Stage 5: prune orphaned Arete notes/decks unless unreadable files block safe pruning."""
    if not config.prune:
        return None
    blockers = [f"{p.name} ({why})" for p, why in unreadable]
    blockers += [f"{p.name} (parse crashed)" for p in unparsed_files]
    if blockers:
        msg = (
            "these Arete files could not be read, so their notes cannot be told apart "
            f"from orphans. Fix them and prune again: {', '.join(blockers)}"
        )
        logger.warning(f"[prune] REFUSED: {msg}")
        return PruneReport("refused", msg)
    return await prune_orphans(
        config,
        recorder,
        anki_bridge,
        logger,
        declared_ids=scanned.arete_ids,
        confirmed=confirm_prune,
        prompt=prompt,
    )


async def run_pipeline(
    config: AppConfig,
    logger: logging.Logger,
    vault_service: VaultService,
    parser: MarkdownParser,
    anki_bridge: SyncBackend,
    cache: ContentCache,
    *,
    confirm_prune: bool | str = False,
    prompt: PruneConfirm | None = None,
    progress_tracker: ProgressTracker | None = None,
    note_sync_factory: Callable[..., Any] = NoteSync,
) -> RunStats:
    """Sync the vault to Anki, then prune if asked.

    `confirm_prune` is the caller's explicit consent to delete. Without it prune asks
    `prompt` at a terminal, and anywhere else returns a preview and deletes nothing.
    Cards are synced by `NoteSync` over the bridge's note store, whichever backend it is.
    """
    if isinstance(parser, MarkdownParser):
        parser.dry_run = config.dry_run
    recorder = RunRecorder()

    # -------- Stage 1: immutable vault snapshot --------
    logger.info("[pipeline] Scanning vault...")
    snap = vault_service.snapshot()
    compatible: list[tuple[Path, dict[str, Any], bool]] = [
        (f.path, f.meta, f.is_fresh) for f in snap.files
    ]

    logger.info(f"[filter] compatible files: {len(compatible)}")
    logger.debug("Compatible files:")
    for c in compatible:
        logger.debug(f"  - {c[0]} (fresh={c[2]})")

    for bad_path, why in snap.unreadable:
        logger.error(f"[vault-error] {bad_path}: unreadable Arete file ({why})")
        recorder.add_error(bad_path, f"unreadable Arete file ({why})")

    updates: list[UpdateItem] = []
    unparsed_files: list[Path] = []
    scanned = VaultClaims()

    if not compatible:
        logger.info("No compatible markdown files found.")
    else:
        failed_files: set[Path] = set()
        compatible, unwritten_ids = _assign_missing_ids(
            compatible, vault_service, parser, config, logger, recorder, failed_files
        )
        _detect_vault_conflicts(compatible, parser, recorder, failed_files)

        assert config.vault_root is not None
        name_index = FilenameIndex(config.vault_root, logger)
        work_items = _parse_vault_files(
            compatible,
            unwritten_ids,
            parser,
            cache,
            name_index,
            logger,
            recorder,
            failed_files,
            unparsed_files,
        )
        scanned = vault_claims(compatible, parser, parsed_items=work_items)
        note_sync = note_sync_factory(anki_bridge, scanned, logger, dry_run=config.dry_run)
        scope = note_sync.session_scope() if hasattr(note_sync, "session_scope") else nullcontext()
        async with scope:
            await note_sync.prefetch(scanned.nid_owners, vault_models(compatible))

            updates = await _sync_batches(
                work_items,
                note_sync,
                recorder,
                failed_files,
                cache,
                logger,
                dry_run=config.dry_run,
                progress_tracker=progress_tracker,
            )
            await _persist_writeback(
                updates,
                compatible,
                vault_service,
                parser,
                note_sync,
                cache,
                config,
                logger,
                recorder,
                failed_files,
            )

    prune_report = await _run_prune_stage(
        config,
        recorder,
        anki_bridge,
        snap.unreadable,
        unparsed_files,
        scanned,
        logger,
        confirm_prune=confirm_prune,
        prompt=prompt,
    )
    return RunStats(
        total_generated=len(updates),
        total_imported=sum(1 for u in updates if u.ok and u.changed is not False),
        total_errors=len(recorder.errors),
        prune=prune_report,
    )
