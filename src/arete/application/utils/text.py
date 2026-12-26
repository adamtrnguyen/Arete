import collections.abc
import hashlib
import json
import re
import unicodedata
from typing import Any

import yaml
import yaml.composer
import yaml.constructor
import yaml.cyaml
import yaml.emitter
import yaml.error
import yaml.parser
import yaml.reader
import yaml.representer
import yaml.resolver
import yaml.scanner
import yaml.serializer

from arete.application.utils.common import sanitize

# ---------- YAML 1.2 Core Schema + safe round-trip dumper ----------


class _Yaml12Resolver(yaml.resolver.BaseResolver):
    """YAML 1.2 Core Schema implicit scalar resolver (matches Obsidian / JS `yaml`).

    Avoids YAML 1.1 traps: `Yes`/`No`/`On`/`Off` stay strings instead of booleans,
    `1:30` stays a string instead of sexagesimal `90`, and `1945-05-08` stays a string.
    """


_YAML12_NULL_RE = re.compile(r"^(?:~|null|Null|NULL|)$")
_YAML12_BOOL_RE = re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$")
_YAML12_INT_RE = re.compile(r"^(?:[-+]?[0-9]+|0o[0-7]+|0x[0-9a-fA-F]+)$")
_YAML12_FLOAT_RE = re.compile(
    r"^(?:[-+]?(?:\.[0-9]+|[0-9]+\.[0-9]*)(?:[eE][-+]?[0-9]+)?"
    r"|[-+]?[0-9]+[eE][-+]?[0-9]+"
    r"|[-+]?\.(?:inf|Inf|INF)"
    r"|\.(?:nan|NaN|NAN))$"
)

_Yaml12Resolver.add_implicit_resolver(
    "tag:yaml.org,2002:null", _YAML12_NULL_RE, ["~", "n", "N", ""]
)
_Yaml12Resolver.add_implicit_resolver("tag:yaml.org,2002:bool", _YAML12_BOOL_RE, list("tTfF"))
_Yaml12Resolver.add_implicit_resolver("tag:yaml.org,2002:int", _YAML12_INT_RE, list("-+0123456789"))
_Yaml12Resolver.add_implicit_resolver(
    "tag:yaml.org,2002:float", _YAML12_FLOAT_RE, list("-+0123456789.")
)
_Yaml12Resolver.add_implicit_resolver("tag:yaml.org,2002:merge", re.compile(r"^(?:<<)$"), ["<"])


class _SafeDumpResolver(yaml.resolver.Resolver):
    """Dumper resolver that quotes strings ambiguous in EITHER YAML 1.1 or YAML 1.2.

    Inherits PyYAML's YAML 1.1 patterns (so `Yes`/`No`/`1:30`/`1945-05-08` get quoted)
    and adds YAML 1.2 patterns (so `0E0`, `0o12`, etc. also get quoted).
    """


_SafeDumpResolver.add_implicit_resolver(
    "tag:yaml.org,2002:float", _YAML12_FLOAT_RE, list("-+0123456789.")
)
_SafeDumpResolver.add_implicit_resolver(
    "tag:yaml.org,2002:int", _YAML12_INT_RE, list("-+0123456789")
)


class _LiteralDumper(
    yaml.emitter.Emitter,
    yaml.serializer.Serializer,
    yaml.representer.SafeRepresenter,
    _SafeDumpResolver,
):
    def __init__(
        self,
        stream,
        default_style=None,
        default_flow_style=False,
        canonical=None,
        indent=None,
        width=None,
        allow_unicode=None,
        line_break=None,
        encoding=None,
        explicit_start=None,
        explicit_end=None,
        version=None,
        tags=None,
        sort_keys=True,
    ):
        """Initialize the literal block-scalar YAML dumper."""
        yaml.emitter.Emitter.__init__(
            self,
            stream,
            canonical=canonical,
            indent=indent,
            width=width,
            allow_unicode=allow_unicode,
            line_break=line_break,
        )
        yaml.serializer.Serializer.__init__(
            self,
            encoding=encoding,
            explicit_start=explicit_start,
            explicit_end=explicit_end,
            version=version,
            tags=tags,
        )
        yaml.representer.SafeRepresenter.__init__(
            self,
            default_style=default_style,
            default_flow_style=default_flow_style,
            sort_keys=sort_keys,
        )
        _SafeDumpResolver.__init__(self)

    def ignore_aliases(self, data):
        return True

    def increase_indent(self, flow=False, indentless=False):
        del indentless
        return super().increase_indent(flow, False)


def _str_representer(dumper, data: str):
    # Use |- literal block scalars for multiline content, LaTeX math/backslashes, and cloze
    # deletions so backslashes and newlines stay literal. Single-line metadata values such as
    # `deck: Biology::Anatomy` remain single-line scalars.
    if "\n" in data or "\\" in data or "$" in data or "{{" in data:
        if data.endswith("\n"):
            data = data.rstrip("\n")
        return dumper.represent_scalar("tag:yaml.org,2002:str", data, style="|")
    return dumper.represent_scalar("tag:yaml.org,2002:str", data)


_LiteralDumper.add_representer(str, _str_representer)


class _SourceInt(int):
    """An int that remembers its YAML text (`007`, `0x1F`), so a rewrite puts it back."""

    source: str


class _SourceFloat(float):
    """A float that remembers its YAML text (`3.10`, `1e3`), so a rewrite puts it back."""

    source: str


_LiteralDumper.add_representer(
    _SourceInt, lambda dumper, n: dumper.represent_scalar("tag:yaml.org,2002:int", n.source)
)
_LiteralDumper.add_representer(
    _SourceFloat, lambda dumper, n: dumper.represent_scalar("tag:yaml.org,2002:float", n.source)
)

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


_BLOCK_SCALAR_HEADER = re.compile(r":\s*[|>](?:[-+]|[1-9]|[-+][1-9]|[1-9][-+]?)?(?:\s+#.*)?$")


def replace_structural_tabs(raw: str) -> str:
    """Replace tabs outside block-scalar bodies with two spaces.

    YAML forbids tabs for indentation, but permits literal tabs inside `|`/`>`
    block-scalar content (e.g., Makefile or Go snippets). Leaving block-scalar
    bodies untouched keeps card code content intact while making tab-indented
    frontmatter parseable.
    """
    if "\t" not in raw:
        return raw
    out: list[str] = []
    block_indent: int | None = None
    for line in raw.split("\n"):
        stripped = line.lstrip(" ")
        if block_indent is not None:
            if not line.strip():
                out.append(line)
                continue
            indent = len(line) - len(stripped)
            if indent > block_indent:
                out.append(line)
                continue
            block_indent = None
        fixed = line.replace("\t", "  ")
        out.append(fixed)
        if _BLOCK_SCALAR_HEADER.search(fixed):
            block_indent = len(fixed) - len(fixed.lstrip(" "))
    return "\n".join(out)


def _is_tab_scanner_error(err: Exception) -> bool:
    return isinstance(err, yaml.scanner.ScannerError) and "\\t" in (err.problem or "")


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

    try:
        # Parse raw first so literal tabs inside block scalars or quoted strings stay intact;
        # only rewrite structural tabs if YAML rejects a tab token.
        try:
            meta = _load_yaml(raw)
        except yaml.scanner.ScannerError as err:
            if "\t" in raw and _is_tab_scanner_error(err):
                meta = _load_yaml(replace_structural_tabs(raw))
            else:
                raise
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
    """Forbid duplicate keys, enforce YAML 1.2 ints, and record 1-based `__line__`.

    A number keeps its value, and its YAML text beside it when the two print differently.
    Text that is a number only under an explicit tag (`!!int 1_000`) is not kept: the dumper
    writes it without the tag, and it would read back as a string.
    """

    def _int_value(self, node) -> int:
        value = self.construct_scalar(node)
        if value.startswith(("0x", "0X")):
            return int(value, 16)
        if value.startswith(("0o", "0O")):
            return int(value, 8)
        try:
            return int(value, 10)
        except ValueError:
            return super().construct_yaml_int(node)

    def construct_yaml_int(self, node):
        value = self._int_value(node)
        if str(value) == node.value or not _YAML12_INT_RE.fullmatch(node.value):
            return value
        kept = _SourceInt(value)
        kept.source = node.value
        return kept

    def construct_yaml_float(self, node):
        value = super().construct_yaml_float(node)
        if not _YAML12_FLOAT_RE.fullmatch(node.value):
            return value
        # Kept even when `str` agrees: the dumper writes some floats otherwise (`1.0e+17`).
        kept = _SourceFloat(value)
        kept.source = node.value
        return kept

    def _construct_mapping_with_merge(self, node, deep: bool) -> dict[Any, Any]:
        seen: set[Any] = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, collections.abc.Hashable):
                raise yaml.constructor.ConstructorError(
                    "while constructing a mapping",
                    node.start_mark,
                    "found unhashable key",
                    key_node.start_mark,
                )
            if key in seen:
                raise yaml.constructor.ConstructorError(
                    None, None, f"found duplicate key '{key}'", key_node.start_mark
                )
            seen.add(key)
        return super().construct_mapping(node, deep)

    def construct_mapping(self, node, deep=False):
        if not isinstance(node, yaml.MappingNode):
            raise yaml.constructor.ConstructorError(
                None, None, f"expected a mapping node, but found {node.id}", node.start_mark
            )
        mapping: dict[Any, Any] = {}
        for key_node, value_node in node.value:
            if key_node.tag == "tag:yaml.org,2002:merge":
                mapping = self._construct_mapping_with_merge(node, deep)
                break
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, collections.abc.Hashable):
                raise yaml.constructor.ConstructorError(
                    "while constructing a mapping",
                    node.start_mark,
                    "found unhashable key",
                    key_node.start_mark,
                )
            if key in mapping:
                raise yaml.constructor.ConstructorError(
                    None, None, f"found duplicate key '{key}'", key_node.start_mark
                )
            mapping[key] = self.construct_object(value_node, deep=deep)
        if isinstance(mapping, dict):
            mapping["__line__"] = node.start_mark.line + 1
        return mapping


_UniqueKeyConstructor.add_constructor(
    "tag:yaml.org,2002:int", _UniqueKeyConstructor.construct_yaml_int
)
_UniqueKeyConstructor.add_constructor(
    "tag:yaml.org,2002:float", _UniqueKeyConstructor.construct_yaml_float
)


class UniqueKeyLoader(
    yaml.reader.Reader,
    yaml.scanner.Scanner,
    yaml.parser.Parser,
    yaml.composer.Composer,
    _UniqueKeyConstructor,
    _Yaml12Resolver,
):
    """Pure-Python YAML 1.2 Core Schema loader forbidding duplicate keys."""

    def __init__(self, stream):
        """Initialize the pure-Python YAML 1.2 loader."""
        yaml.reader.Reader.__init__(self, stream)
        yaml.scanner.Scanner.__init__(self)
        yaml.parser.Parser.__init__(self)
        yaml.composer.Composer.__init__(self)
        _UniqueKeyConstructor.__init__(self)
        _Yaml12Resolver.__init__(self)


class _CLoaderBase(yaml.cyaml.CParser, _UniqueKeyConstructor, _Yaml12Resolver):
    def __init__(self, stream):
        """Initialize the libyaml YAML 1.2 loader."""
        yaml.cyaml.CParser.__init__(self, stream)
        _UniqueKeyConstructor.__init__(self)
        _Yaml12Resolver.__init__(self)


# libyaml parses about 9x faster than UniqueKeyLoader, and the two must give one answer.
# libyaml words errors differently and its marks carry no snippet, so a document it rejects
# is parsed again by UniqueKeyLoader, whose exception is the one raised. The inputs the
# two read differently go straight to UniqueKeyLoader: a BOM inside the text, a `#` right
# after a block scalar header (`|#`), an explicit tag (`a: !` is null in PyYAML, '' in
# libyaml), tabs (`key:\tval` is accepted by libyaml but rejected by PyYAML), and a `?`
# inside a plain scalar in a flow collection (`[what?]`).
_FastUniqueKeyLoader: type | None = (
    _CLoaderBase if getattr(yaml, "__with_libyaml__", False) else None
)
_PURE_PYTHON_ONLY = re.compile(r"[\ufeff\t]|[|>][-+0-9]*#|(?:^|[\s\[{,:])!", re.MULTILINE)


def _yaml_child_nodes(node: Any) -> list[Any]:
    """Return immediate child nodes of a PyYAML mapping or sequence node."""
    if isinstance(node, yaml.MappingNode):
        return [child for pair in node.value for child in pair]
    return list(node.value)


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
        child_in_flow = in_flow or bool(node.flow_style)
        stack.extend((child, child_in_flow) for child in _yaml_child_nodes(node))
    return False


def _needs_flow_qmark_check(raw: str) -> bool:
    return "?" in raw and ("[" in raw or "{" in raw)


def _load_yaml(raw: str) -> Any:
    if _FastUniqueKeyLoader is None or _PURE_PYTHON_ONLY.search(raw) is not None:
        return yaml.load(raw, Loader=UniqueKeyLoader)  # noqa: S506 - SafeLoader subclass
    loader = _FastUniqueKeyLoader(raw)
    try:
        node = loader.get_single_node()
        if node is None:
            return None
        if not (_needs_flow_qmark_check(raw) and _flow_scalar_has_question_mark(node)):
            return loader.construct_document(node)
    except Exception:  # noqa: S110 - UniqueKeyLoader below raises the error users see
        pass
    finally:
        loader.dispose()
    return yaml.load(raw, Loader=UniqueKeyLoader)  # noqa: S506 - SafeLoader subclass


def compose_yaml(raw: str) -> yaml.Node | None:
    """Compose `raw` to a PyYAML node tree using libyaml when safe, else UniqueKeyLoader."""
    if _FastUniqueKeyLoader is None or _PURE_PYTHON_ONLY.search(raw) is not None:
        return yaml.compose(raw, UniqueKeyLoader)
    loader = _FastUniqueKeyLoader(raw)
    try:
        node = loader.get_single_node()
        if node is None:
            return None
        if not (_needs_flow_qmark_check(raw) and _flow_scalar_has_question_mark(node)):
            return node
    except Exception:  # noqa: S110 - UniqueKeyLoader below raises the error users see
        pass
    finally:
        loader.dispose()
    return yaml.compose(raw, UniqueKeyLoader)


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

    try:
        # PyYAML's own scanner rejects illegal structural tabs with exact line/column
        # while permitting literal tabs inside block scalars and quoted strings.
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

    Only called when raw YAML fails to parse so valid block scalars are never
    touched by line-level regexes. All *formatting* (block scalars, indentation,
    quote styles) is handled by the ``_LiteralDumper`` round-trip in ``apply_fixes``.
    """
    # Tabs outside block-scalar bodies → spaces (YAML forbids tabs for indentation)
    fm_text = replace_structural_tabs(fm_text)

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

    Phase 1: Minimal text pre-processing (only if raw YAML fails to parse).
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

    # Phase 1: only run regex text recovery when raw YAML actually fails to parse.
    needs_recovery = False
    try:
        parsed_raw = _load_yaml(original_fm)
        if parsed_raw is not None and not isinstance(parsed_raw, dict):
            return original
    except yaml.YAMLError:
        needs_recovery = True

    if needs_recovery:
        preprocessed_fm = _preprocess_frontmatter_text(original_fm)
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
    return hashlib.md5(
        json.dumps(payload, ensure_ascii=False).encode("utf-8"), usedforsecurity=False
    ).hexdigest()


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


def _next_plain_stop(text: str, start: int, n: int) -> int:
    """Index of the end of the next plain-text chunk (next backtick or after next newline)."""
    next_nl = text.find("\n", start)
    next_bt = text.find("`", start)
    if next_nl == -1:
        return next_bt if next_bt != -1 else n
    if next_bt != -1 and next_bt < next_nl:
        return next_bt
    return next_nl + 1


def _fence_line_step(
    text: str, start: int, n: int, fence: tuple[str, int] | None
) -> tuple[bool, int, tuple[str, int] | None]:
    """Check a line starting at `start` for fenced-code continuation, close, or open."""
    line_end = text.find("\n", start)
    line_end = n if line_end == -1 else line_end
    next_i = line_end + (1 if line_end < n else 0)
    spec = _fence_spec(text[start:line_end])
    if fence is not None:
        closed = bool(spec and spec[0] == fence[0] and spec[1] >= fence[1] and not spec[2].strip())
        return True, next_i, None if closed else fence
    if spec is not None and not (spec[0] == "`" and "`" in spec[2]):
        return True, next_i, (spec[0], spec[1])
    return False, start, None


def _flush_plain(plain: list[str], segments: list[tuple[bool, str]]) -> None:
    """Append accumulated plain chunks to `segments` and clear `plain`."""
    if plain:
        segments.append((False, "".join(plain)))
        plain.clear()


def _consume_inline_code(
    text: str, start: int, plain: list[str], segments: list[tuple[bool, str]]
) -> int:
    """Consume a backtick run starting at `start` into `segments` or `plain`; return next index."""
    end = _backtick_run_end(text, start)
    close_end = _find_closing_backticks(text, end, end - start)
    if close_end != -1:
        _flush_plain(plain, segments)
        segments.append((True, text[start:close_end]))
        return close_end
    plain.append(text[start:end])
    return end


def _consume_fence_line(
    text: str,
    start: int,
    n: int,
    fence: tuple[str, int] | None,
    plain: list[str],
    segments: list[tuple[bool, str]],
) -> tuple[bool, int, tuple[str, int] | None]:
    """Handle a line start at `start` if it opens, continues, or closes a fenced code block."""
    if start != 0 and text[start - 1] != "\n":
        return False, start, fence
    is_fence, next_i, next_fence = _fence_line_step(text, start, n, fence)
    if not is_fence:
        return False, start, fence
    if fence is None:
        _flush_plain(plain, segments)
    segments.append((True, text[start:next_i]))
    return True, next_i, next_fence


def split_markdown_code_segments(text: str) -> list[tuple[bool, str]]:
    """Split markdown text into `(is_code, segment)` runs preserving fences and inline code."""
    if "`" not in text and "~" not in text:
        return [(False, text)] if text else []
    segments: list[tuple[bool, str]] = []
    plain: list[str] = []
    i, n = 0, len(text)
    fence: tuple[str, int] | None = None

    while i < n:
        handled, next_i, fence = _consume_fence_line(text, i, n, fence, plain, segments)
        if handled:
            i = next_i
            continue

        if text[i] == "`":
            i = _consume_inline_code(text, i, plain, segments)
            continue

        stop = _next_plain_stop(text, i, n)
        plain.append(text[i:stop])
        i = stop

    _flush_plain(plain, segments)
    return segments
