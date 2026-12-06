import hashlib
import json
import re
import unicodedata
from typing import Any

import yaml  # type: ignore
import yaml.constructor
import yaml.error
import yaml.scanner  # type: ignore

from .common import sanitize

# ---------- YAML dumper that preserves multiline strings & math ----------


class _LiteralDumper(yaml.SafeDumper):
    def ignore_aliases(self, data):
        return True


def _str_representer(dumper, data: str):
    # Triggers for |- block scalar: matching Obsidian plugin.
    # Exclude characters common in keys like '_' and '^' to avoid unnecessary quoting.
    triggers = ("\n", "\t", "$", "\\", "{", "}", "~", "'", '"', ":", "[", "]", "#")
    if "\n" in data or any(ch in data for ch in triggers):
        if data.endswith("\n"):
            data = data.rstrip("\n")
        return dumper.represent_scalar("tag:yaml.org,2002:str", data, style="|")
    return dumper.represent_scalar("tag:yaml.org,2002:str", data)


_LiteralDumper.add_representer(str, _str_representer)

# ---------- Filename normalization ----------


def normalize_filename(name: str) -> str:
    """Normalize a filename string to NFC for cross-platform comparison.

    macOS APFS/HFS+ stores filenames in NFD (decomposed: e.g., 'é' = 'e' + U+0301),
    while user-typed strings in YAML frontmatter are typically NFC (composed: 'é' = U+00E9).
    Both forms render identically but compare as unequal at the byte level.

    Apply this to any string used as a key for filename-based lookup so that
    `Cramér-Rao Lower Bound` typed by the user matches the on-disk filename
    regardless of the form macOS hands back via pathlib.
    """
    return unicodedata.normalize("NFC", name)


# ---------- Frontmatter helpers ----------


def frontmatter_slice(text: str) -> str | None:
    """The raw YAML block between opening and closing `---`, found by string search alone.

    Returns "" when the text has no opening `---` line, and None when the opening `---`
    never closes (so callers can distinguish frontmatterless notes from unclosed YAML).
    """
    text = text.lstrip("\ufeff")
    first_end = text.find("\n")
    first_line = text if first_end == -1 else text[:first_end]
    if first_line.strip() != "---":
        return ""
    if first_end == -1:
        return None
    pos = first_end
    while (pos := text.find("\n---", pos)) != -1:
        line_end = text.find("\n", pos + 1)
        line = text[pos + 1 :] if line_end == -1 else text[pos + 1 : line_end]
        if line.rstrip() == "---":
            return text[first_end + 1 : pos]
        pos += 1
    return None


def split_frontmatter(md_text: str) -> tuple[list[str], int | None] | None:
    """Split into lines and find the frontmatter's closing `---`, line by line, no regex.

    None when the first line is not `---`. Otherwise (lines, end): lines[end] is the
    closing `---`, or end is None when the frontmatter never closes.
    """
    lines = md_text.split("\n")
    if lines[0].strip() != "---":
        return None
    for i, line in enumerate(lines[1:], start=1):
        if line.rstrip() == "---":  # column 0: an indented --- is a rule inside `Back: |`
            return lines, i
    return lines, None


def _add_line_offset(meta: Any, offset: int = 1) -> None:
    """Shift `__line__` annotations from frontmatter-relative to 1-based file lines."""
    if isinstance(meta, dict):
        if "__line__" in meta:
            meta["__line__"] += offset
        for v in meta.values():
            _add_line_offset(v, offset)
    elif isinstance(meta, list):
        for v in meta:
            _add_line_offset(v, offset)


def parse_frontmatter(md_text: str) -> tuple[dict[str, Any], str]:
    """Parse YAML frontmatter from markdown text.

    Uses line-by-line parsing instead of regex for reliability.
    """
    # Handle potential BOM (Byte Order Mark)
    md_text = md_text.lstrip("\ufeff")

    split = split_frontmatter(md_text)
    if split is None:
        return {}, md_text
    lines, yaml_end_line = split
    if yaml_end_line is None:
        return {}, md_text

    raw = "\n".join(lines[1:yaml_end_line])
    body = "\n".join(lines[yaml_end_line + 1 :])

    # Fix tabs (common user error)
    if "\t" in raw:
        raw = raw.replace("\t", "  ")

    try:
        # Use our custom loader to get line numbers and handle duplicates
        meta = _load_yaml(raw)
        if meta is None:
            meta = {}
        elif not isinstance(meta, dict):
            return {
                "__yaml_error__": f"Frontmatter must be a YAML mapping, got {type(meta).__name__}."
            }, md_text

        # Add offset to __line__ to make it absolute (account for opening ---)
        _add_line_offset(meta, offset=1)

    except Exception as e:
        return {"__yaml_error__": str(e)}, md_text

    return meta, body


class _UniqueKeyConstructor(yaml.constructor.SafeConstructor):
    """Forbid duplicate keys and record each mapping's 1-based line as `__line__`."""

    def construct_mapping(self, node, deep=False):
        mapping = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=deep)
            if key in mapping:
                raise yaml.constructor.ConstructorError(
                    None, None, f"found duplicate key '{key}'", key_node.start_mark
                )
            mapping.add(key)

        result = super().construct_mapping(node, deep)
        if isinstance(result, dict):
            # Inject line number (1-based)
            result["__line__"] = node.start_mark.line + 1
        return result


class UniqueKeyLoader(_UniqueKeyConstructor, yaml.SafeLoader):
    """Pure-Python YAML loader that forbids duplicate keys. Its errors are the ones shown."""


# libyaml parses about 9x faster than UniqueKeyLoader, and the two must give one answer.
# libyaml words errors differently and its marks carry no snippet, so a document it rejects
# is parsed again by UniqueKeyLoader, whose exception is the one raised. The inputs the
# two read differently go straight to UniqueKeyLoader: a BOM inside the text, a `#` right
# after a block scalar header (`|#`), an explicit tag (`a: !` is null in PyYAML, '' in
# libyaml), and a `?` inside a plain scalar in a flow collection (`[what?]`).
_FastUniqueKeyLoader: type | None = (
    type("_FastUniqueKeyLoader", (_UniqueKeyConstructor, yaml.CSafeLoader), {})
    if getattr(yaml, "__with_libyaml__", False)
    else None
)
_PURE_PYTHON_ONLY = re.compile(r"\ufeff|[|>][-+0-9]*#|(?:^|[\s\[{,:])!", re.MULTILINE)


def _flow_scalar_has_question_mark(root: Any) -> bool:
    """Whether a scalar inside a flow collection contains `?` (libyaml reads it, PyYAML not)."""
    stack = [(root, False)]
    seen: set[int] = set()
    while stack:
        node, in_flow = stack.pop()
        if id(node) in seen:
            continue
        seen.add(id(node))
        if isinstance(node, yaml.ScalarNode):
            if in_flow and "?" in node.value:
                return True
            continue
        in_flow = in_flow or bool(node.flow_style)
        if isinstance(node, yaml.MappingNode):
            stack.extend((n, in_flow) for pair in node.value for n in pair)
        else:
            stack.extend((n, in_flow) for n in node.value)
    return False


def _load_yaml(raw: str) -> Any:
    if _FastUniqueKeyLoader is None or _PURE_PYTHON_ONLY.search(raw) is not None:
        return yaml.load(raw, Loader=UniqueKeyLoader)
    loader = _FastUniqueKeyLoader(raw)
    try:
        node = loader.get_single_node()
        if node is None:
            return None
        if not _flow_scalar_has_question_mark(node):
            return loader.construct_document(node)
    except Exception:  # noqa: S110 - UniqueKeyLoader below raises the error users see
        pass
    finally:
        loader.dispose()
    return yaml.load(raw, Loader=UniqueKeyLoader)


def validate_frontmatter(md_text: str) -> dict[str, Any]:
    """Parse frontmatter and raise detailed exceptions on failure.

    Use line-by-line parsing instead of regex for reliability.
    Return the metadata dict if successful.
    """
    # Handle potential BOM (Byte Order Mark)
    md_text = md_text.lstrip("\ufeff")

    split = split_frontmatter(md_text)
    if split is None:
        return {}
    lines, yaml_end_line = split

    if yaml_end_line is None:
        # Unclosed frontmatter
        err = yaml.scanner.ScannerError(
            problem="Unclosed YAML frontmatter. Found starting '---' but no closing '---'.",
            problem_mark=yaml.error.Mark("name", 0, 1, -1, "", 0),
        )
        raise err

    # Extract YAML content
    yaml_lines = lines[1:yaml_end_line]
    raw = "\n".join(yaml_lines)

    # Offset for line numbers (opening --- is line 0)
    offset = 1

    # Strict validation: Explicitly forbid tabs anywhere in frontmatter
    if "\t" in raw:
        tab_index = raw.find("\t")
        lines_before_tab = raw[:tab_index].count("\n")

        # Mark.line is 0-based: opening `---` is line 0, first YAML line is line 1.
        err = yaml.scanner.ScannerError(
            problem="found character '\\t' that cannot start any token",
            problem_mark=yaml.error.Mark("name", 0, lines_before_tab + offset, -1, "", 0),
        )
        raise err

    try:
        meta = _load_yaml(raw)
        if meta is None:
            meta = {}
        elif not isinstance(meta, dict):
            raise yaml.constructor.ConstructorError(
                None,
                None,
                f"Frontmatter must be a YAML mapping, got {type(meta).__name__}.",
                yaml.error.Mark("name", 0, 0, 0, "", 0),
            )
        _add_line_offset(meta, offset=offset)
        return meta
    except yaml.YAMLError as e:
        # Adjust the line number in the exception to match the file
        if hasattr(e, "problem_mark"):
            e.problem_mark.line += offset  # type: ignore
        raise e


def scrub_internal_keys(d: Any) -> Any:
    """Recursively remove keys starting with __."""
    if isinstance(d, dict):
        return {k: scrub_internal_keys(v) for k, v in d.items() if not k.startswith("__")}
    elif isinstance(d, list):
        return [scrub_internal_keys(v) for v in d]
    return d


def rebuild_markdown_with_frontmatter(meta: dict[str, Any], body: str) -> str:
    clean_meta = scrub_internal_keys(meta)
    yaml_text = yaml.dump(
        clean_meta,
        Dumper=_LiteralDumper,
        sort_keys=False,
        allow_unicode=True,
        default_flow_style=False,
        width=10**9,
    )
    return f"---\n{yaml_text}---\n{body}"


def _extract_frontmatter_bounds(md_text: str) -> tuple[str, int, int] | None:
    """Extract frontmatter content and its character bounds from markdown text.

    Returns (yaml_content, start_index, end_index) or None if no frontmatter.
    Uses line-by-line parsing (no regex).
    """
    split = split_frontmatter(md_text)
    if split is None:
        return None
    lines, end = split
    if end is None:
        return None
    start = len(lines[0]) + 1  # After opening ---\n
    yaml_content = "\n".join(lines[1:end])
    return yaml_content, start, start + len(yaml_content)


def _quote_template_tag(match: re.Match[str]) -> str:
    prefix, inner = match.group(1), match.group(2)
    # Never quote Anki cloze deletions (`{{c1::...}}`) — they are valid text, not templates.
    if re.match(r"c\d+::", inner):
        return match.group(0)
    return f'{prefix}"{{{{{inner}}}}}"'


def _preprocess_frontmatter_text(fm_text: str) -> str:
    """Minimal text fixes to make broken YAML parseable.

    Only fixes syntax issues that would prevent ``yaml.load`` from succeeding.
    All *formatting* (block scalars, indentation, quote styles) is handled by
    the ``_LiteralDumper`` round-trip in ``apply_fixes``.
    """
    # Tabs → spaces (YAML spec forbids tabs for indentation)
    if "\t" in fm_text:
        fm_text = fm_text.replace("\t", "  ")

    # Quote bare template tags when the entire value is `{{...}}` (not Cloze `{{cN::...}}`
    # and not a value with trailing text or content inside a block scalar).
    fm_text = re.sub(
        r"^([ \t]*-?[ \t]*[^:\n]+:[ \t]*)\{\{([^}\n]+)\}\}[ \t]*$",
        _quote_template_tag,
        fm_text,
        flags=re.MULTILINE,
    )

    # Fix invalid inline block scalar start on a mapping value: `key: | '...'` → `key: '...'`.
    # Uses `[ \t]*` (never `\s*`) so valid multi-line block scalars whose first line starts
    # with a quote (`Front: |\n  'line 1'`) are untouched.
    fm_text = re.sub(
        r"^([ \t]*-?[ \t]*[^:\n]+:[ \t]*)\|[-+]?[ \t]*(['\"])",
        r"\1\2",
        fm_text,
        flags=re.MULTILINE,
    )

    return fm_text


def _fix_frontmatter_dict(meta: dict) -> dict:
    """Structural fixes on the parsed frontmatter dict."""
    # Add missing cards list when deck/model present
    has_deck_or_model = "deck" in meta or "model" in meta
    if has_deck_or_model and "cards" not in meta:
        meta["cards"] = []
    return meta


def apply_fixes(md_text: str) -> str:
    """Fix common frontmatter issues via parse → fix dict → dump.

    Phase 1: Minimal text pre-processing (make broken YAML parseable).
    Phase 2: Parse to dict, fix structure, dump with _LiteralDumper
             (handles block scalars, indentation, quote styles automatically).
    If Phase 2 still fails to parse, returns the original text unchanged rather than
    writing partially-mutated unparseable YAML back to disk.
    """
    original = md_text
    bom = "\ufeff" if md_text.startswith("\ufeff") else ""
    md_text = md_text[len(bom) :]

    # Strip leading empty frontmatter blocks
    md_text = md_text.lstrip()
    while re.match(r"^---\s*\n(\s*\n)*---\s*\n", md_text):
        md_text = re.sub(r"^---\s*\n(\s*\n)*---\s*\n", "", md_text, count=1)
        md_text = md_text.lstrip()

    bounds = _extract_frontmatter_bounds(md_text)
    if bounds is None:
        return bom + md_text

    original_fm, fm_start, fm_end = bounds

    # Phase 1: text-level pre-processing
    preprocessed_fm = _preprocess_frontmatter_text(original_fm)

    # Apply text fixes if needed
    if preprocessed_fm != original_fm:
        md_text = md_text[:fm_start] + preprocessed_fm + md_text[fm_end:]

    # Phase 2: parse → fix dict → dump
    meta, body = parse_frontmatter(md_text)

    if not meta or "__yaml_error__" in meta:
        return original  # Refuse to write unparseable output; leave the file untouched

    meta = _fix_frontmatter_dict(meta)

    return bom + rebuild_markdown_with_frontmatter(meta, body)


def card_content_hash(
    model: str,
    deck: str,
    tags: list[str],
    fields: dict[str, str],
    nid: str | None = None,
    cid: str | None = None,
) -> str:
    """The md5 of everything Anki receives for a card, which sync compares to the cache.

    Changing what goes in changes every hash, but an ordinary sync skips files whose
    stat is unchanged, so old hashes only go stale; --force or --clear-cache re-sends all.
    """
    payload = {
        "model": model,
        "deck": deck,
        "tags": tags,
        "fields": {k: sanitize(v) for k, v in sorted(fields.items())},
        "nid": nid,
        "cid": None if nid else cid,
    }
    return hashlib.md5(json.dumps(payload, ensure_ascii=False).encode("utf-8")).hexdigest()


def _fence_spec(line: str) -> tuple[str, int, str] | None:
    stripped = line.lstrip(" ")
    if len(line) - len(stripped) > 3 or not stripped or stripped[0] not in ("`", "~"):
        return None
    ch = stripped[0]
    run = len(stripped) - len(stripped.lstrip(ch))
    return (ch, run, stripped[run:]) if run >= 3 else None


def _backtick_run_end(text: str, pos: int) -> int:
    end = pos
    while end < len(text) and text[end] == "`":
        end += 1
    return end


def _find_closing_backticks(text: str, start: int, run_len: int) -> int:
    """Index right after the matching backtick run before a blank line, or -1."""
    para_end = text.find("\n\n", start)
    limit = para_end if para_end != -1 else len(text)
    k = start
    while k < limit:
        if text[k] != "`":
            k += 1
            continue
        end = _backtick_run_end(text, k)
        if end - k == run_len:
            return end
        k = end
    return -1


def split_markdown_code_segments(text: str) -> list[tuple[bool, str]]:
    """Split markdown text into `(is_code, segment)` runs preserving fences and inline code."""
    segments: list[tuple[bool, str]] = []
    plain: list[str] = []
    i, n = 0, len(text)
    fence: tuple[str, int] | None = None

    def flush_plain() -> None:
        if plain:
            segments.append((False, "".join(plain)))
            plain.clear()

    while i < n:
        if i == 0 or text[i - 1] == "\n":
            line_end = text.find("\n", i)
            line_end = n if line_end == -1 else line_end
            next_i = line_end + (1 if line_end < n else 0)
            spec = _fence_spec(text[i:line_end])
            if fence is not None:
                segments.append((True, text[i:next_i]))
                if spec and spec[0] == fence[0] and spec[1] >= fence[1] and not spec[2].strip():
                    fence = None
                i = next_i
                continue
            if spec is not None and not (spec[0] == "`" and "`" in spec[2]):
                flush_plain()
                fence = (spec[0], spec[1])
                segments.append((True, text[i:next_i]))
                i = next_i
                continue

        if text[i] == "`":
            end = _backtick_run_end(text, i)
            close_end = _find_closing_backticks(text, end, end - i)
            if close_end != -1:
                flush_plain()
                segments.append((True, text[i:close_end]))
                i = close_end
                continue
            plain.append(text[i:end])
            i = end
            continue

        plain.append(text[i])
        i += 1

    flush_plain()
    return segments
