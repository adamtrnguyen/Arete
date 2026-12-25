import logging
import os
import re
import shutil
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote

from arete.application.utils.fs import file_md5
from arete.application.utils.text import normalize_filename, split_markdown_code_segments
from arete.domain.constants import MEDIA_DIR_NAMES
from arete.domain.reconciliation import allow_media_copy

# Image and wikilink patterns
_MD_IMG_DEST = r'<[^>\r\n]+>(?:\s+(?:"[^"]*"|\'[^\']*\'))?|(?:[^()\\\r\n]|\\.|\([^()\r\n]*\))+'
_COMBINED_IMG_RE = re.compile(rf"!\[\[([^\]]+)\]\]|!\[[^\]]*\]\(({_MD_IMG_DEST})\)")
WIKILINK_RE = re.compile(r"(?<!!)\[\[([^\]]+)\]\]")  # [[Target]] or [[Target|display]]
_MD_IMG_TITLE_RE = re.compile(r'^(.*?)\s+("[^"]*"|\'[^\']*\')$')
# A Markdown image that names no vault file: a URL, or the image's own bytes.
_NOT_A_FILE_RE = re.compile(r"(?:[a-z]+://|data:)", re.IGNORECASE)


def _same_bytes(cand: Path, src: Path) -> bool:
    """Return True iff `cand` and `src` exist with identical size and MD5 content."""
    try:
        return cand.stat().st_size == src.stat().st_size and file_md5(cand) == file_md5(src)
    except Exception as e:
        logging.getLogger(__name__).debug(f"[media] could not compare {cand} with {src}: {e}")
        return False


def _media_target(dest_dir: Path, src: Path) -> tuple[str, bool]:
    """The name `src` gets in `dest_dir`, and whether that file already holds its bytes."""
    base = normalize_filename(src.name)
    cand = dest_dir / base
    if not cand.exists():
        return base, False
    if _same_bytes(cand, src):
        return base, True
    norm_path = Path(base)
    stem, suf = norm_path.stem, norm_path.suffix
    short = file_md5(src)[:8]
    hashed = f"{stem}_{short}{suf}"
    hashed_cand = dest_dir / hashed
    return hashed, hashed_cand.exists() and _same_bytes(hashed_cand, src)


def snapshot_media_dep(src: Path, dest_name: str) -> dict[str, Any]:
    """Capture an attachment's stat and digest so warm cache hits detect image-only edits."""
    st = src.stat()
    return {
        "src": str(src),
        "dest": dest_name,
        "mtime_ns": st.st_mtime_ns,
        "size": st.st_size,
        "md5": file_md5(src),
    }


def _single_media_dep_fresh(dep: dict[str, Any], anki_media_dir: Path, now: float) -> bool:
    """True iff one recorded attachment dependency is intact on disk and in `anki_media_dir`."""
    src_str = dep.get("src")
    dest_name = dep.get("dest")
    mtime_ns = dep.get("mtime_ns")
    size = dep.get("size")
    md5 = dep.get("md5")
    if not (
        isinstance(src_str, str)
        and isinstance(dest_name, str)
        and isinstance(mtime_ns, int)
        and isinstance(size, int)
        and isinstance(md5, str)
    ):
        return False
    if not (anki_media_dir / dest_name).is_file():
        return False
    src = Path(src_str)
    try:
        st = src.stat()
    except OSError:
        return False
    if (st.st_mtime_ns, st.st_size) != (mtime_ns, size):
        return False
    # Guard same-tick / same-size overwrites on small or recently-modified files.
    if size <= 1_048_576 or abs(now - st.st_mtime) < 2.0:
        try:
            return file_md5(src) == md5
        except OSError:
            return False
    return True


def media_deps_fresh(deps: list[dict[str, Any]] | None, anki_media_dir: Path) -> bool:
    """True iff every recorded attachment dependency still matches disk and Anki's media dir.

    An embed that found no file (`_record_unresolved_embed`) is never fresh.
    """
    if not deps:
        return True
    now = time.time()
    return all(
        isinstance(dep, dict) and _single_media_dep_fresh(dep, anki_media_dir, now) for dep in deps
    )


def _copy_to_anki_media(
    src: Path, anki_media_dir: Path, logger: logging.Logger, *, dry_run: bool = False
) -> str | None:
    try:
        media_name, present = _media_target(anki_media_dir, src)
        dest = anki_media_dir / media_name
        # A source that IS the destination still fails as copy2 would (SameFileError),
        # so that embed keeps resolving as it always has.
        if present and os.path.samefile(src, dest):
            if dry_run:
                logger.warning(f"[media] failed to copy '{src}': source and destination match")
                return None
            shutil.copy2(src, dest)
        if allow_media_copy(dry_run, True, present):
            anki_media_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dest)
            logger.debug(f"[media] copied {src} → {dest}")
        elif dry_run:
            if not present:
                logger.debug(f"[dry-run] [media] would copy {src} → {dest}")
        else:
            logger.debug(f"[media] {dest} already holds {src}")
        return media_name
    except Exception as e:
        logger.warning(f"[media] failed to copy '{src}': {e}")
        return None


def _index_dir(top: str, idx: dict[str, list[Path]]) -> None:
    """Add the files under `top` to `idx` in os.walk's top-down order, as resolved paths.

    A regular file's resolved path is its resolved directory plus its name, so only a
    symlink needs its own resolve() and is_file(). Symlinked directories are not entered.
    """
    try:
        with os.scandir(top) as it:
            entries = list(it)
    except OSError:
        return
    real_dir: list[Path] = []  # `top` resolved, once, on its first regular file
    subdirs: list[str] = []
    for entry in entries:
        if _is_dir(entry):
            if not entry.is_symlink():
                subdirs.append(entry.path)
            continue
        path = _resolved_file(entry, top, real_dir)
        if path is not None:
            idx.setdefault(normalize_filename(entry.name), []).append(path)
    for sub in subdirs:
        _index_dir(sub, idx)


def _is_dir(entry: os.DirEntry) -> bool:
    try:
        return entry.is_dir()
    except OSError:
        return False


def _resolved_file(entry: os.DirEntry, top: str, real_dir: list[Path]) -> Path | None:
    try:
        if entry.is_symlink():
            p = Path(entry.path)
            return p.resolve() if p.is_file() else None
        if not entry.is_file(follow_symlinks=False):
            return None
    except OSError:
        return None
    if not real_dir:
        real_dir.append(Path(top).resolve())
    return real_dir[0] / entry.name


def build_filename_index(vault_root: Path, logger: logging.Logger) -> dict[str, list[Path]]:
    idx: dict[str, list[Path]] = {}
    for root in MEDIA_DIR_NAMES:
        base = vault_root / root
        if base.is_dir():
            _index_dir(str(base), idx)

    logger.debug(f"[media-index] entries={len(idx)}")
    return idx


class FilenameIndex(dict[str, list[Path]]):
    """The vault's attachment index, walked on the first image lookup that needs it.

    A sync whose cards embed no image never walks the attachment folders.
    """

    def __init__(self, vault_root: Path, logger: logging.Logger):
        """Hold what the walk needs; the walk itself waits for `ensure_built`."""
        super().__init__()
        self._vault_root = vault_root
        self._logger = logger
        self._built = False

    def ensure_built(self) -> None:
        if not self._built:
            self._built = True
            self.update(build_filename_index(self._vault_root, self._logger))


def _resolve_candidate_paths(
    md_path: Path, vault_root: Path, raw: str, name_index: dict[str, list[Path]] | None = None
) -> list[Path]:
    target = unquote(raw).strip()
    if "|" in target:
        target = target.split("|", 1)[0].strip()
    p = Path(target)
    vault_resolved = vault_root.resolve()

    candidates: list[Path] = []
    if not p.is_absolute():
        for raw_cand in (md_path.parent / p, vault_root / p):
            resolved = raw_cand.resolve()
            if resolved.is_relative_to(vault_resolved):
                candidates.append(resolved)

    filename = p.name
    if isinstance(name_index, FilenameIndex) and filename:
        name_index.ensure_built()
    if name_index and filename:
        norm = normalize_filename(filename)
        candidates.extend(name_index.get(norm) or name_index.get(filename) or [])

    seen, uniq = set(), []
    for c in candidates:
        if c not in seen:
            uniq.append(c)
            seen.add(c)
    return uniq


def _split_markdown_image_target(raw: str) -> tuple[str, str]:
    """Separate a Markdown image target from an optional trailing title (`"..."` / `'...'`)."""
    title_match = _MD_IMG_TITLE_RE.match(raw)
    if title_match:
        target = title_match.group(1).strip()
        title_suffix = f" {title_match.group(2)}"
    else:
        target = raw
        title_suffix = ""
    if len(target) >= 2 and target.startswith("<") and target.endswith(">"):
        target = target[1:-1].strip()
    return target, title_suffix


def _record_media_dep(
    cand: Path,
    media_name: str,
    deps: list[dict[str, Any]] | None,
    logger: logging.Logger,
) -> None:
    """Append a media dependency snapshot for `cand` when `deps` tracking is enabled."""
    if deps is None:
        return
    try:
        deps.append(snapshot_media_dep(cand, media_name))
    except OSError as e:
        logger.warning(f"[media] failed to snapshot '{cand}': {e}")


def _record_unresolved_embed(raw: str, deps: list[dict[str, Any]] | None) -> None:
    """Note an embed that reached no file, so its card is rendered again on the next sync.

    The attachment can arrive later (a sync client, a paste) without the note changing. The
    entry has no `src`, which `media_deps_fresh` never counts as fresh.
    """
    if deps is not None:
        deps.append({"unresolved": raw})


def _copy_first_existing(
    candidates: list[Path],
    anki_media_dir: Path,
    logger: logging.Logger,
    *,
    warn_on_copy_fail: bool = False,
    dry_run: bool = False,
    deps: list[dict[str, Any]] | None = None,
) -> str | None:
    """Copy the first existing file in `candidates` into `anki_media_dir` and return its name."""
    for cand in candidates:
        if not (cand.exists() and cand.is_file()):
            continue
        media_name = _copy_to_anki_media(cand, anki_media_dir, logger, dry_run=dry_run)
        if media_name:
            _record_media_dep(cand, media_name, deps, logger)
            return media_name
        if warn_on_copy_fail:
            logger.warning(f"[media] Copy failed for '{cand}'")
        else:
            return None
    return None


def transform_images_in_text(
    text: str,
    md_path: Path,
    vault_root: Path,
    anki_media_dir: Path,
    logger: logging.Logger,
    name_index: dict[str, list[Path]] | None = None,
    *,
    dry_run: bool = False,
    deps: list[dict[str, Any]] | None = None,
) -> str:
    def repl_wikilink(m: re.Match[str], raw: str) -> str:
        candidates = _resolve_candidate_paths(md_path, vault_root, raw, name_index=name_index)
        media_name = _copy_first_existing(
            candidates,
            anki_media_dir,
            logger,
            warn_on_copy_fail=True,
            dry_run=dry_run,
            deps=deps,
        )
        if media_name:
            return f"![]({media_name})"
        logger.warning(f"[media] missing file for embed '{raw}' in {md_path}")
        _record_unresolved_embed(raw, deps)
        return m.group(0)

    def repl_markdown_img(m: re.Match[str], raw_group: str) -> str:
        raw = raw_group.strip()
        target_raw, title_suffix = _split_markdown_image_target(raw)
        if _NOT_A_FILE_RE.match(target_raw):
            return m.group(0)
        candidates = _resolve_candidate_paths(
            md_path, vault_root, target_raw, name_index=name_index
        )
        media_name = _copy_first_existing(
            candidates, anki_media_dir, logger, dry_run=dry_run, deps=deps
        )
        if not media_name:
            _record_unresolved_embed(target_raw, deps)
            return m.group(0)
        start = m.start(2) - m.start(0)
        end = m.end(2) - m.start(0)
        return m.group(0)[:start] + media_name + title_suffix + m.group(0)[end:]

    def _repl_any(m: re.Match[str]) -> str:
        if m.group(1) is not None:
            return repl_wikilink(m, m.group(1))
        return repl_markdown_img(m, m.group(2))

    def _transform_plain(segment: str) -> str:
        return _COMBINED_IMG_RE.sub(_repl_any, segment)

    return "".join(
        seg if is_code else _transform_plain(seg)
        for is_code, seg in split_markdown_code_segments(text)
    )


def transform_wikilinks_to_uri(text: str, vault_name: str) -> str:
    """Convert ``[[Target]]`` and ``[[Target|display]]`` wikilinks to ``obsidian://open`` URIs.

    Skips fenced code blocks and inline code spans so syntax like ``arr[[0]]`` stays intact.
    """

    def _repl(m: re.Match) -> str:
        raw = m.group(1)
        if "|" in raw:
            target, display = raw.split("|", 1)
        else:
            target = raw
            display = raw
        target = target.strip()
        display = display.strip()
        uri = f"obsidian://open?vault={quote(vault_name)}&file={quote(target)}"
        return f"[{display}]({uri})"

    return "".join(
        seg if is_code else WIKILINK_RE.sub(_repl, seg)
        for is_code, seg in split_markdown_code_segments(text)
    )
