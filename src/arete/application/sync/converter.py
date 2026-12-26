"""Markdown to Anki HTML conversion logic."""

from __future__ import annotations

import re
import threading

import markdown
from markdown.extensions import Extension
from markdown.postprocessors import Postprocessor
from markdown.preprocessors import Preprocessor

from arete.application.utils.text import split_markdown_code_segments

# The library that turns markdown into HTML, with its version. Two versions can render the
# same text differently (nested emphasis is one case), so a render cached under one is not
# reused under another.
RENDERER_LIBRARY = f"markdown {markdown.__version__}"

# A line prefix made only of blockquote markers ("> ", ">> ", "  > ").
_QUOTE_PREFIX = re.compile(r"[ \t]*(?:>[ \t]?)+")
_QUOTE_LINE = re.compile(r"(?m)^[ \t]*(?:>[ \t]?)+")
_MATH_PLACEHOLDER_RE = re.compile(r"MATHPLACEHOLDER\d+END")


class MathProtectExtension(Extension):
    """Extension to avoid converting markdown within math blocks."""

    def extendMarkdown(self, md: markdown.Markdown) -> None:
        math_preprocessor = MathPreprocessor(md)
        math_postprocessor = MathPostprocessor(md, math_preprocessor.placeholders)

        md.preprocessors.register(math_preprocessor, "math_block_processor", 25)
        md.postprocessors.register(math_postprocessor, "math_block_restorer", 25)


class MathPreprocessor(Preprocessor):
    def __init__(self, md: markdown.Markdown) -> None:
        """Initialize MathPreprocessor."""
        super().__init__(md)
        self.counter: int = 0
        self.placeholders: dict[str, str] = {}

        # MathJax delimiters, which Anki renders.
        self.fmt_display: str = r"\[{math}\]"
        self.fmt_inline: str = r"\({math}\)"

    def run(self, lines: list[str]) -> list[str]:
        # Reset per conversion. The markdown instance is reused globally.
        self.counter = 0
        self.placeholders.clear()

        for line in lines:
            if "$" in line:
                break
        else:
            return lines
        lines_joined = "\n".join(lines)
        lines_processed = self._replace_math_delimiters(lines_joined)
        return lines_processed.split("\n")

    def _replace_math_delimiters(self, text: str) -> str:
        out: list[str] = []
        at_line_start = True
        for is_code, segment in split_markdown_code_segments(text):
            if is_code:
                out.append(segment)
            else:
                out.append(self._replace_math_in_plain(segment, at_line_start=at_line_start))
            if segment:
                at_line_start = segment.endswith("\n")
        return "".join(out)

    def _replace_math_in_plain(self, text: str, *, at_line_start: bool) -> str:
        out: list[str] = []
        i = 0
        n = len(text)
        while i < n:
            if text[i] == "$" and not self._is_escaped(text, i):
                replacement, next_i = self._consume_math(text, i, at_line_start=at_line_start)
                out.append(replacement)
                i = next_i
                continue
            out.append(text[i])
            i += 1
        return "".join(out)

    def _consume_math(self, text: str, i: int, *, at_line_start: bool) -> tuple[str, int]:
        n = len(text)
        if i + 1 < n and text[i + 1] == "$":
            close = self._find_display_close(text, i + 2)
            if close == -1:
                return "$$", i + 2
            content = text[i + 2 : close]
            nl = text.rfind("\n", 0, i)
            if nl != -1 or at_line_start:
                line_head = text[nl + 1 : i]
                if _QUOTE_PREFIX.fullmatch(line_head):
                    # Inside a blockquote/callout: every continuation line carries
                    # the `> ` marker, which is Markdown syntax, not math.
                    content = _QUOTE_LINE.sub("", content)
            return self._store_math(content, is_display=True), close + 2

        if i + 1 < n and not text[i + 1].isspace():
            close = self._find_inline_close(text, i + 1)
            if close != -1:
                return self._store_math(text[i + 1 : close], is_display=False), close + 1

        return "$", i + 1

    @staticmethod
    def _is_escaped(text: str, idx: int) -> bool:
        backslashes = 0
        j = idx - 1
        while j >= 0 and text[j] == "\\":
            backslashes += 1
            j -= 1
        return (backslashes % 2) == 1

    def _find_display_close(self, text: str, start: int) -> int:
        j = start
        while j < len(text) - 1:
            if text[j] == "$" and text[j + 1] == "$" and not self._is_escaped(text, j):
                return j
            j += 1
        return -1

    def _find_inline_close(self, text: str, start: int) -> int:
        j = start
        while j < len(text):
            if text[j] == "\n":
                return -1
            # No Pandoc "closer followed by a digit is prose" rule: the vault writes
            # `$\sim$100x` and Obsidian renders it as math, so arete must too.
            if text[j] == "$" and not self._is_escaped(text, j) and not text[j - 1].isspace():
                return j
            j += 1
        return -1

    def _store_math(self, content: str, is_display: bool) -> str:
        # Terminated, so a digit written right after the math cannot extend the token
        # and leak a placeholder onto the card ("$n$1").
        placeholder = f"MATHPLACEHOLDER{self.counter}END"
        self.counter += 1
        # The math goes into HTML verbatim, so `&`/`<`/`>` must be escaped or the browser
        # reads HTML5 legacy entities (`a&not`) or tags (`\(a<b\) and \(c>`). MathJax reads
        # the unescaped text.
        content = content.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        if is_display:
            self.placeholders[placeholder] = self.fmt_display.format(math=content)
        else:
            self.placeholders[placeholder] = self.fmt_inline.format(math=content)
        return placeholder


class MathPostprocessor(Postprocessor):
    def __init__(self, md: markdown.Markdown, placeholders: dict[str, str]) -> None:
        """Initialize MathPostprocessor."""
        super().__init__(md)
        self.placeholders: dict[str, str] = placeholders

    def run(self, text: str) -> str:
        if not self.placeholders:
            return text

        # Replace complete placeholder tokens only; the END terminator keeps
        # MATHPLACEHOLDER1END from matching inside MATHPLACEHOLDER10END.
        def restore(match: re.Match[str]) -> str:
            placeholder = match.group(0)
            return self.placeholders.get(placeholder, placeholder)

        return _MATH_PLACEHOLDER_RE.sub(restore, text)


_md_local = threading.local()


def markdown_to_anki_html(text: str) -> str:
    """Convert markdown text to Anki-compatible HTML (thread-safe).

    Includes special handling for MathJax protection.
    """
    raw_instance = getattr(_md_local, "instance", None)
    if isinstance(raw_instance, markdown.Markdown):
        md_instance = raw_instance
        md_instance.reset()
    else:
        md_instance = markdown.Markdown(
            extensions=[
                "fenced_code",
                "tables",
                MathProtectExtension(),
            ]
        )
        _md_local.instance = md_instance

    return md_instance.convert(text)
