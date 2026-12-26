"""The bundled AnkiConnect add-on's own code, run against a real collection without Anki's GUI.

The add-on (`arete_ankiconnect/`) imports `aqt` at module level, so it cannot be imported in a
test. Its action methods only touch the collection, though. This module compiles the parts it
needs straight from the add-on's source files (`AnkiConnect`, its action mixins, `util.api`,
`util.MediaType`, the reply formatters, `arete.get_obsidian_source`) and runs them against an
`anki.Collection` in `tmp_path`. Nothing is copied: an edit to the add-on is what runs here.

`AddonHost.http` has the signature of `AnkiConnectClient._http_request`, so the adapter can
talk to the add-on's real request handler with no socket in between.
"""

from __future__ import annotations

import ast
import asyncio
import base64
import contextlib
import enum
import functools
import glob
import hashlib
import hmac
import inspect
import json
import logging
import os
import re
import tempfile
import threading
import time
import types
import unicodedata
from collections.abc import Iterator
from pathlib import Path
from typing import Any

# anki.collection first: importing anki.notes or anki.cards before it is a circular import.
import anki
import anki._backend
import anki.collection
import anki.lang
import anki.notes
import anki.utils
from anki.cards import Card
from anki.collection import (
    Collection,
    DeckIdLimit,
    ExportAnkiPackageOptions,
    ImportAnkiPackageRequest,
)
from anki.consts import MODEL_CLOZE
from anki.errors import NotFoundError
from anki.notes import Note

ADDON_DIR = Path(__file__).resolve().parents[2] / "arete_ankiconnect"

_ACTION_MODULES: tuple[tuple[str, str], ...] = (
    ("actions_arete.py", "AreteActions"),
    ("actions_decks.py", "DeckActions"),
    ("actions_notes.py", "NoteActions"),
    ("actions_cards.py", "CardActions"),
    ("actions_models.py", "ModelActions"),
    ("actions_media.py", "MediaActions"),
    ("actions_gui.py", "GuiActions"),
)


def load_addon_names(filename: str, names: list[str], namespace: dict[str, Any]) -> dict[str, Any]:
    """Compile only the named top-level definitions of an add-on source file into `namespace`."""
    path = ADDON_DIR / filename
    tree = ast.parse(path.read_text(encoding="utf-8"))
    nodes = [n for n in tree.body if getattr(n, "name", None) in names]
    missing = set(names) - {getattr(n, "name", None) for n in nodes}
    if missing:
        raise LookupError(f"{filename} defines none of {sorted(missing)}")
    module = ast.Module(body=nodes, type_ignores=[])
    exec(compile(module, str(path), "exec"), namespace)
    return namespace


def addon_get_obsidian_source():
    """The add-on's `_obsidian_source` parser, `arete_ankiconnect/arete.py:get_obsidian_source`."""
    return load_addon_names("arete.py", ["get_obsidian_source"], {})["get_obsidian_source"]


@functools.cache
def _addon_class() -> type:
    util = types.SimpleNamespace(
        setting=lambda _key: None,
        MAX_MEDIA_BYTES=64 * 1024 * 1024,
    )
    util_ns = load_addon_names(
        "util.py",
        ["api", "MediaType", "requirePackageFileAccess", "validatePackagePath"],
        {
            "enum": enum,
            "Path": Path,
            "_PACKAGE_EXTENSIONS": frozenset({".apkg", ".colpkg"}),
            "setting": lambda key: util.setting(key),
        },
    )
    util.api = util_ns["api"]
    util.MediaType = util_ns["MediaType"]
    util.requirePackageFileAccess = util_ns["requirePackageFileAccess"]
    util.validatePackagePath = util_ns["validatePackagePath"]
    web_ns = load_addon_names("web.py", ["format_success_reply", "format_exception_reply"], {})
    shared: dict[str, Any] = {
        "anki": anki,
        "int_time": anki.utils.int_time,
        "field_checksum": anki.utils.field_checksum,
        "contextlib": contextlib,
        "threading": threading,
        "util": util,
        "Card": Card,
        "Note": Note,
        "DeckIdLimit": DeckIdLimit,
        "ExportAnkiPackageOptions": ExportAnkiPackageOptions,
        "ImportAnkiPackageRequest": ImportAnkiPackageRequest,
        "NotFoundError": NotFoundError,
        "MODEL_CLOZE": MODEL_CLOZE,
        "base64": base64,
        "glob": glob,
        "hashlib": hashlib,
        "hmac": hmac,
        "inspect": inspect,
        "json": json,
        "logging": logging,
        "logger": logging.getLogger("arete_ankiconnect"),
        "os": os,
        "Path": Path,
        "re": re,
        "tempfile": tempfile,
        "time": time,
        "unicodedata": unicodedata,
        "_SENSITIVE_CARD_KEYS": frozenset(
            {
                "did",
                "id",
                "ivl",
                "lapses",
                "left",
                "mod",
                "nid",
                "odid",
                "odue",
                "ord",
                "queue",
                "reps",
                "type",
                "usn",
            }
        ),
        **web_ns,
    }
    for filename, cls_name in _ACTION_MODULES:
        load_addon_names(filename, [cls_name], shared)
    return load_addon_names("__init__.py", ["AnkiConnect"], shared)["AnkiConnect"]


class _Window:
    """The part of `aqt.mw` the add-on's collection actions reach: the collection, a reset, a progress bar."""

    def __init__(self, col: Collection):
        self.col = col

    def reset(self) -> None:
        """Anki redraws its UI here; there is no UI."""

    @property
    def progress(self) -> _Window:
        """`mw.progress.start()` and `finish()` show a busy cursor; there is no UI."""
        return self

    def start(self) -> None:
        """A busy cursor; there is no UI."""

    def finish(self) -> None:
        """A busy cursor; there is no UI."""


_I18N: list[Any] = []


@contextlib.contextmanager
def _anki_i18n() -> Iterator[None]:
    """Set the translation backend Anki's GUI sets at start-up, for the call only.

    The add-on's duplicate check strips HTML through `anki.lang.current_i18n`, which only the
    GUI sets. It is restored afterwards, so the rest of the test session sees the library as
    the direct backend sees it in production.
    """
    if not _I18N:
        _I18N.append(anki._backend.RustBackend(langs=["en"]))
    saved = anki.lang.current_i18n
    anki.lang.current_i18n = _I18N[0]
    try:
        yield
    finally:
        anki.lang.current_i18n = saved


class AddonHost:
    """The add-on's request handler over an open collection, as Anki runs it."""

    def __init__(self, collection_path: Path):
        """Open the collection the add-on will act on; `close` releases it."""
        self.col = Collection(str(collection_path))
        cls = _addon_class()
        addon = cls.__new__(cls)
        # `__init__` is skipped because it starts the web server; set what it sets.
        addon.log = None
        addon.timer = None
        addon.acceptNotifier = None
        addon.refreshTimer = None
        addon.refreshPendingSince = 0.0
        addon.refreshing = False
        addon._permissionPromptOpen = False
        addon.actions = addon.buildActionTable()
        addon.window = lambda: _Window(self.col)
        # The add-on defers one UI refresh per burst of writes on a Qt timer; there is no UI.
        addon.scheduleRefresh = lambda: None
        self._addon = addon
        self.actions: list[str] = []

    async def http(self, payload: dict, *, timeout: float | None = None) -> Any:
        """Answer one AnkiConnect request with the add-on's own handler."""
        del timeout
        await asyncio.sleep(0)  # a real transport yields, so concurrent callers interleave
        self.actions.append(payload.get("action", ""))
        if payload.get("action") == "multi":
            self.actions.extend(a.get("action", "") for a in payload["params"]["actions"])
        with _anki_i18n():
            return self._addon.handler(payload)

    def close(self) -> None:
        self.col.close()
