import copy
import hashlib
import logging
from collections import defaultdict
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from arete.application.sync.id_writeback import (
    CardIds,
    generate_arete_id,
    read_exact,
    write_card_ids,
    write_exact,
)
from arete.application.utils.common import sanitize
from arete.application.utils.fs import iter_markdown_files, read_text_and_newline, replace_text
from arete.application.utils.text import (
    frontmatter_slice,
    parse_frontmatter,
    rebuild_markdown_with_frontmatter,
)
from arete.domain.interfaces import ContentCache
from arete.domain.models import UpdateItem
from arete.domain.reconciliation import allow_cache_commit
from arete.domain.vault import ScannedFile, VaultSnapshot, classify_frontmatter

# _quick_check_file reasons for an Arete file whose cards (and nids) could not be read.
UNREADABLE_REASONS = ("stat_error", "read_error", "no_or_bad_yaml", "invalid_cards")

# Stat-cache meta for a file whose text is not an Arete note. The entry matches only the
# mtime and size it was read at, so any edit (one that adds `arete:` included) misses it
# and the file is read again. A reader that knows only `arete: true` entries sees a miss.
NOT_ARETE_META: dict[str, Any] = {"__not_arete__": True}


def card_needs_id_write(card: Any, nid: str | None, cid: str | None) -> bool:
    """Whether `card` does not already hold the requested `nid`/`cid` values."""
    if not (nid or cid):
        return False
    if not isinstance(card, dict):
        return True
    anki = card.get("anki")
    if not isinstance(anki, dict):
        return True
    if nid and sanitize(anki.get("nid", "")).strip() != nid:
        return True
    return bool(cid and sanitize(anki.get("cid", "")).strip() != cid)


class VaultService:
    def __init__(self, root: Path, cache: ContentCache, ignore_cache: bool = False):
        """Initialize VaultService."""
        self.root = root
        self.cache = cache
        self.ignore_cache = ignore_cache
        self.logger = logging.getLogger(__name__)
        # Arete files the last scan could not read. Their note ids are unknowable, so
        # nothing in Anki can be proven orphaned while this is non-empty (see prune).
        self.unreadable: list[tuple[Path, str]] = []
        # Plain notes read by this scan: (path, mtime, size) at the stat before the read.
        self._not_arete: list[tuple[Path, float, int]] = []
        # This run's frontmatter parses by path: (text, untouched meta, body).
        self._parsed: dict[Path, tuple[str, dict[str, Any], str]] = {}
        # Exact LF-normalized text synced for each file this run (None if diverged mid-run).
        self._snapshots: dict[Path, str | None] = {}
        # Stat (mtime_ns, size) observed on a stat-cache hit (guards concurrent edits).
        self._warm_stats: dict[Path, tuple[int, int]] = {}
        # The last apply_updates' cards whose ids could not be written: (file, index, why).
        self.write_refused: list[tuple[Path, int, str]] = []

    def parse(
        self, md_path: Path, text: str, *, copy_meta: bool = True
    ) -> tuple[dict[str, Any], str]:
        """parse_frontmatter(text), reusing this run's parse of the same text of this file.

        The caller owns the meta it gets when `copy_meta=True` (default): a reused parse is
        a deep copy. Read-only callers may pass `copy_meta=False` to skip cloning.
        Every stage still reads the file itself, so an edit made during the sync is seen.
        The text is parsed with LF line endings, so the scan (`read_text`, which turns CRLF
        into LF) and the id write-back (`read_exact`, which keeps it) share one parse of a
        CRLF note; the meta is the same either way, and the body comes back with LF.
        """
        text = text.replace("\r\n", "\n")
        hit = self._parsed.get(md_path)
        if hit is not None and hit[0] == text:
            return (copy.deepcopy(hit[1]) if copy_meta else hit[1]), hit[2]
        meta, body = parse_frontmatter(text)
        stored = copy.deepcopy(meta) if copy_meta else meta
        self._parsed[md_path] = (text, stored, body)
        return meta, body

    def snapshot(self) -> VaultSnapshot:
        """Scan the vault once and return an immutable `VaultSnapshot` of files and failures."""
        self.unreadable = []
        self._not_arete = []
        self._parsed = {}
        self._snapshots = {}
        self._warm_stats = {}
        if self.cache and not self.ignore_cache:
            try:
                self.cache.preload()
            except Exception as e:
                self.logger.warning(f"[vault] cache preload skipped: {e}")
        files: list[ScannedFile] = []

        def failed_directory(exc: OSError) -> None:
            self.unreadable.append((Path(exc.filename or self.root), f"scan_error:{exc}"))

        for p in iter_markdown_files(self.root, onerror=failed_directory):
            ok, _, reason, meta, is_fresh = self._quick_check_file(p)
            if not ok and reason and reason.startswith(UNREADABLE_REASONS):
                self.unreadable.append((p, reason))
            if ok and meta:
                cards_count = len(meta.get("cards", []))
                self.logger.debug(f"[vault] Accepted {p.name} cards={cards_count} fresh={is_fresh}")
                mtime_ns, size = self._warm_stats.get(p, (0, 0))
                files.append(
                    ScannedFile(
                        path=p,
                        meta=meta,
                        is_fresh=is_fresh,
                        text=self._snapshots.get(p),
                        mtime_ns=mtime_ns,
                        size=size,
                    )
                )
            else:
                self.logger.debug(f"[vault] Skipped {p.name}: {reason}")
        self._remember_not_arete()
        return VaultSnapshot(tuple(files), tuple(self.unreadable))

    def scan_for_compatible_files(self) -> Iterable[tuple[Path, dict[str, Any], bool]]:
        """Iterate over compatible files from one `VaultSnapshot` scan."""
        snap = self.snapshot()
        for entry in snap.files:
            yield entry.path, entry.meta, entry.is_fresh

    def _remember_not_arete(self) -> None:
        """Store this scan's plain notes in the stat cache, in one transaction."""
        rows = [(p, "", NOT_ARETE_META, mtime, size) for p, mtime, size in self._not_arete]
        self._not_arete = []
        if not rows or not self.cache:
            return
        try:
            self.cache.set_file_metas(rows)
        except Exception as e:
            self.logger.warning(f"[cache] could not record {len(rows)} plain notes: {e}")

    def _card_position(self, cards: list[Any], u: UpdateItem) -> int | None:
        """Where to write this card's nid/cid: found by its Arete id, not its position.

        A card inserted or moved while a sync ran shifts every index after it, and writing
        by position then stamped one card's nid onto another card.
        """
        arete_id = u.note.arete_id if u.note else None
        if arete_id:
            for i, c in enumerate(cards):
                if isinstance(c, dict) and sanitize(c.get("id", "")).strip() == arete_id:
                    return i
            self.logger.warning(
                f"[write] {u.source_file.name}: card {arete_id} moved or vanished during "
                f"sync; not writing nid {u.new_nid} (the next sync reconciles it)"
            )
            return None
        i = u.source_index - 1  # a card without an id: position is all there is
        return i if 0 <= i < len(cards) else None

    def _lookup_stat_cache(
        self, md_file: Path, mtime: float, size: int, mtime_ns: int
    ) -> tuple[bool, int, str | None, dict[str, Any] | None, bool] | None:
        """Return a cached quick-check result for unchanged `(mtime, size)`, or None on miss."""
        if not self.cache or self.ignore_cache:
            return None
        try:
            cached_meta = self.cache.get_file_meta_by_stat(md_file, mtime, size)
            if cached_meta == NOT_ARETE_META:
                return (False, 0, "not_arete_file", None, False)
            if cached_meta and classify_frontmatter(cached_meta) == "valid":
                cards = cached_meta.get("cards", [])
                self._warm_stats[md_file] = (mtime_ns, size)
                return (True, len(cards), None, cached_meta, False)
        except Exception as e:
            self.logger.warning(f"[vault] cache miss (error) for {md_file.name}: {e}")
        return None

    @staticmethod
    def _frontmatter_skip_reason(text: str) -> str | None:
        """Screen frontmatter text before full YAML parsing; return reason or None to parse."""
        # Inspect frontmatter only (never prose body) so a plain note mentioning `arete:`
        # in body text is never misclassified as broken YAML.
        fm = frontmatter_slice(text)
        if fm == "":
            return "not_arete_file"
        if fm is None:
            return "no_or_bad_yaml" if "arete" in text else "not_arete_file"
        if "arete" not in fm and "\\" not in fm:
            return "not_arete_file"
        return None

    def _quick_check_file(
        self, md_file: Path
    ) -> tuple[bool, int, str | None, dict[str, Any] | None, bool]:
        # Returns: (ok, num_cards, reason, meta, is_fresh)
        try:
            st = md_file.stat()
            mtime, size = st.st_mtime, st.st_size
        except Exception as e:
            return (False, 0, f"stat_error:{e}", None, True)

        if (cached := self._lookup_stat_cache(md_file, mtime, size, st.st_mtime_ns)) is not None:
            return cached

        try:
            text = md_file.read_text(encoding="utf-8", errors="strict")
        except Exception as e:
            return (False, 0, f"read_error:{e}", None, True)

        if reason := self._frontmatter_skip_reason(text):
            if reason == "not_arete_file":
                self._not_arete.append((md_file, mtime, size))
            return (False, 0, reason, None, True)

        meta, _body = self.parse(md_file, text)
        status = classify_frontmatter(meta)
        if status == "invalid_yaml":
            return (False, 0, "no_or_bad_yaml", None, True)
        if status == "plain":
            self._not_arete.append((md_file, mtime, size))
            return (False, 0, "not_arete_file", None, True)
        if status == "invalid_cards":
            return (False, 0, "invalid_cards", None, True)
        if status == "empty_cards":
            return (False, 0, "no_cards", None, True)

        cards = meta["cards"]
        # Deckless `arete: true` notes fall back consistently to `default_deck` in MarkdownParser
        # across normal, `--force`, and warm-cache runs.
        # An Arete file enters the stat cache in record_synced, after its cards reached
        # Anki. Writing it here let a dry run, or a run where a card failed, hide the edit
        # from every later sync. Only plain notes are remembered by the scan itself.
        self._snapshots[md_file] = text.replace("\r\n", "\n")
        return (True, len(cards), None, meta, True)

    def _snapshot_matches(self, md_path: Path, normalized_text: str) -> bool:
        """True unless this run tracked a synced snapshot that differs from `normalized_text`."""
        if md_path not in self._snapshots:
            return True
        expected = self._snapshots[md_path]
        return expected is not None and normalized_text == expected

    def _prepare_synced_row(
        self, md_path: Path
    ) -> tuple[Path, str, dict[str, Any], float, int] | None:
        """Build a stat-cache row for one synced file, or None if unstable/invalid."""
        st = md_path.stat()
        text = md_path.read_text(encoding="utf-8")
        st_after = md_path.stat()
        stat_stable = (st_after.st_mtime_ns, st_after.st_size) == (
            st.st_mtime_ns,
            st.st_size,
        )
        snapshot_matches = self._snapshot_matches(md_path, text.replace("\r\n", "\n"))
        meta = (
            self.parse(md_path, text, copy_meta=False)[0]
            if (stat_stable and snapshot_matches)
            else None
        )
        meta_valid = bool(meta) and "__yaml_error__" not in meta
        if not allow_cache_commit(
            dry_run=False,
            file_failed=False,
            snapshot_matches=snapshot_matches,
            stat_stable=stat_stable,
            meta_valid=meta_valid,
        ):
            if not snapshot_matches:
                self.logger.info(
                    f"[cache] {md_path.name} changed during sync; skipping cache commit"
                )
            return None
        assert meta is not None
        file_hash = hashlib.md5(text.encode("utf-8"), usedforsecurity=False).hexdigest()
        return (md_path, file_hash, meta, st.st_mtime, st.st_size)

    def record_synced(self, paths: Iterable[Path]) -> None:
        """Mark files as synced in the stat cache, so the next run can skip them.

        Call only for files whose every card reached Anki, and never on a dry run.
        Refuses to commit if the file changed since the snapshot that was synced.
        """
        if not self.cache:
            return
        rows: list[tuple[Path, str, dict[str, Any], float, int]] = []
        for md_path in paths:
            try:
                if (row := self._prepare_synced_row(md_path)) is not None:
                    rows.append(row)
            except Exception as e:
                self.logger.warning(f"[cache] could not record {md_path.name} as synced: {e}")
        if not rows:
            return
        try:
            self.cache.set_file_metas(rows)
        except Exception as e:
            self.logger.warning(f"[cache] could not record {len(rows)} synced files: {e}")

    def format_vault(self, dry_run: bool = False) -> int:
        """Scan and re-serialize all compatible files to normalize YAML.

        A file keeps its line endings (LF or CRLF), whatever the OS.
        Return the number of files updated.
        """
        count = 0
        for entry in self.snapshot().files:
            md_path = entry.path
            try:
                text, newline = read_text_and_newline(md_path)
                fresh_meta, body = self.parse(md_path, text)
                if not fresh_meta or "__yaml_error__" in fresh_meta:
                    continue

                # Rebuild using our dumper (which now uses |-)
                new_text = rebuild_markdown_with_frontmatter(fresh_meta, body)

                if new_text != text:
                    if dry_run:
                        self.logger.info(f"[dry-run] Would format {md_path.name}")
                    else:
                        replace_text(md_path, new_text, newline)
                        self.logger.debug(f"[format] {md_path.name}: normalized YAML")
                    count += 1
            except Exception as e:
                self.logger.error(f"[error] formatting {md_path.name}: {e}")

        return count

    def card_lines(self, md_path: Path) -> dict[int, int]:
        """Each card's start line in the file as it is now, by card index (1-based)."""
        try:
            meta, _ = self.parse(md_path, md_path.read_text(encoding="utf-8"), copy_meta=False)
        except Exception as e:
            self.logger.warning(f"[vault] could not read card lines of {md_path.name}: {e}")
            return {}
        if not meta or "__yaml_error__" in meta:
            return {}
        return {
            idx: int(card["__line__"])
            for idx, card in enumerate(meta.get("cards") or [], start=1)
            if isinstance(card, dict) and "__line__" in card
        }

    def assign_ids(
        self, md_path: Path, dry_run: bool = False
    ) -> tuple[int, dict[str, Any], dict[int, str]]:
        """Give each card without an `id` a new Arete id, one inserted line per card.

        Returns (ids assigned, the file's meta with them, refused cards by 0-based index).
        A refusal writes nothing and assigns nothing; a dry run writes nothing and returns
        the meta the write would give. Raises when the file cannot be read or written.
        """
        text = read_exact(md_path)
        meta, body = self.parse(md_path, text)
        cards = meta.get("cards")
        edits = [
            CardIds(i, id=generate_arete_id())
            for i, card in enumerate(cards if isinstance(cards, list) else [])
            if isinstance(card, dict) and not sanitize(card.get("id", "")).strip()
        ]
        if not edits:
            return 0, meta, {}
        lf_only = "\r\n" not in text
        result = write_card_ids(text, edits, preparsed=(meta, body) if lf_only else None)
        if result.refused or result.text == text:
            return 0, meta, result.refused
        if not dry_run:
            write_exact(md_path, result.text)
            self._snapshots[md_path] = result.text.replace("\r\n", "\n")
        if lf_only and result.meta is not None and result.body is not None:
            self._parsed[md_path] = (result.text, copy.deepcopy(result.meta), result.body)
            return len(edits), result.meta, {}
        new_meta, _ = self.parse(md_path, result.text)
        return len(edits), new_meta, {}

    def _pre_writeback_clean(self, md_path: Path, st_before, normalized_text: str) -> bool:
        """True iff `md_path` had not diverged from this run's synced snapshot before write-back."""
        if md_path in self._snapshots:
            return self._snapshot_matches(md_path, normalized_text)
        if md_path in self._warm_stats:
            return (st_before.st_mtime_ns, st_before.st_size) == self._warm_stats[md_path]
        return True

    def _record_refused_writes(
        self,
        md_path: Path,
        edits: list[tuple[UpdateItem, CardIds]],
        refused: dict[int, str],
    ) -> None:
        """Record and log cards whose IDs could not be written back into `md_path`."""
        for u, e in edits:
            if e.index in refused:
                why = refused[e.index]
                self.write_refused.append((md_path, u.source_index, why))
                self.logger.error(
                    f"[write] {md_path.name} #{u.source_index}: not writing its "
                    f"Anki ids, {why}; the file is unchanged"
                )

    def _apply_file_updates(self, md_path: Path, ups: list[UpdateItem], *, dry_run: bool) -> bool:
        """Apply nid/cid write-back to a single file; return True when written to disk."""
        st_before = md_path.stat()
        text = read_exact(md_path)
        meta, body = self.parse(md_path, text)
        if not meta or "__yaml_error__" in meta:
            return False
        cards = meta.get("cards", [])
        edits = [
            (u, CardIds(i, nid=u.new_nid, cid=u.new_cid))
            for u in ups
            if (i := self._card_position(cards, u)) is not None
            and card_needs_id_write(cards[i], u.new_nid, u.new_cid)
        ]
        if not edits:
            return False
        lf_only = "\r\n" not in text
        result = write_card_ids(
            text, [e for _, e in edits], preparsed=(meta, body) if lf_only else None
        )
        if result.refused:
            self._record_refused_writes(md_path, edits, result.refused)
            return False
        if result.text == text:
            return False
        if dry_run:
            self.logger.info(f"[dry-run] Would write nid/cid into {md_path}")
            return False
        pre_clean = self._pre_writeback_clean(md_path, st_before, text.replace("\r\n", "\n"))
        write_exact(md_path, result.text)
        self._snapshots[md_path] = result.text.replace("\r\n", "\n") if pre_clean else None
        if lf_only and result.meta is not None and result.body is not None:
            self._parsed[md_path] = (result.text, copy.deepcopy(result.meta), result.body)
        self.logger.debug(f"[write] {md_path}: persisted nid/cid into frontmatter")
        return True

    def apply_updates(self, updates: list[UpdateItem], dry_run: bool = False) -> set[Path]:
        """Write new nids/cids into the cards' frontmatter; the files written.

        Only the id lines change (`id_writeback`). A card whose ids cannot be written that
        way, or whose file cannot be read or replaced, is listed in `write_refused` as
        (file, card index, reason), and its file is left as it was.
        """
        written: set[Path] = set()
        self.write_refused = []
        by_file: dict[Path, list[UpdateItem]] = defaultdict(list)
        for u in updates:
            if u.ok and (u.new_nid or u.new_cid):
                by_file[u.source_file].append(u)

        for md_path, ups in by_file.items():
            try:
                if self._apply_file_updates(md_path, ups, dry_run=dry_run):
                    written.add(md_path)
            except Exception as e:
                self.logger.error(f"[error] write-updates {md_path.as_posix()}: {e}")
                self.write_refused += [
                    (md_path, u.source_index, f"the write failed: {e}") for u in ups
                ]
        return written
