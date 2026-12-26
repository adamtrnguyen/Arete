"""Unit tests for the bundled `arete_ankiconnect` add-on modules and actions."""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import importlib.util
import json
import os
import socket
import sys
import time
import types
from pathlib import Path
from typing import Any

import pytest

from tests.e2e.addon_host import ADDON_DIR, AddonHost, load_addon_names


def _call(host: AddonHost, action: str, **params: Any) -> dict[str, Any]:
    return asyncio.run(host.http({"action": action, "version": 6, "params": params}))


def _ok(host: AddonHost, action: str, **params: Any) -> Any:
    reply = _call(host, action, **params)
    assert reply["error"] is None, f"{action}: {reply['error']}"
    return reply["result"]


def _seed(host: AddonHost, count: int = 2, deck: str = "Default") -> list[tuple[int, int]]:
    did = host.col.decks.id(deck)
    model = host.col.models.by_name("Basic")
    out: list[tuple[int, int]] = []
    for i in range(count):
        note = host.col.new_note(model)
        note["Front"] = f"front {i}"
        note["Back"] = f"back {i}"
        host.col.add_note(note, did)
        (cid,) = note.card_ids()
        out.append((int(note.id), int(cid)))
    return out


def _load_web_module(settings: dict[str, Any] | None = None) -> types.ModuleType:
    """Load `arete_ankiconnect/web.py` directly with a stub `util` package."""
    cfg = {
        "apiVersion": 6,
        "webBindAddress": "127.0.0.1",
        "webBindPort": 0,
        "webBacklog": 16,
        "webCorsOriginList": ["http://localhost"],
        "ignoreOriginList": [],
    }
    if settings:
        cfg.update(settings)

    pkg_name = "_test_addon_web_pkg"
    pkg = types.ModuleType(pkg_name)
    pkg.__path__ = [str(ADDON_DIR)]
    util_mod = types.ModuleType(f"{pkg_name}.util")
    util_mod.setting = lambda k: cfg[k]  # type: ignore[attr-defined]
    pkg.util = util_mod  # type: ignore[attr-defined]

    spec = importlib.util.spec_from_file_location(f"{pkg_name}.web", ADDON_DIR / "web.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    saved = {k: sys.modules.get(k) for k in (pkg_name, f"{pkg_name}.util", f"{pkg_name}.web")}
    sys.modules[pkg_name] = pkg
    sys.modules[f"{pkg_name}.util"] = util_mod
    sys.modules[f"{pkg_name}.web"] = mod
    try:
        spec.loader.exec_module(mod)
    finally:
        for k, v in saved.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v
    return mod


def _load_util_module(addon_dir: Path, get_config_fn) -> tuple[types.ModuleType, dict[str, Any]]:
    """Load `arete_ankiconnect/util.py` with fake `aqt.mw.addonManager`."""
    fake_manager = types.SimpleNamespace(
        addonFromModule=lambda _name: "arete_ankiconnect",
        addonsFolder=lambda _addon: str(addon_dir),
        getConfig=get_config_fn,
    )
    fake_aqt = types.ModuleType("aqt")
    fake_aqt.mw = types.SimpleNamespace(addonManager=fake_manager)  # type: ignore[attr-defined]
    fake_anki = types.ModuleType("anki")
    fake_anki_sync = types.ModuleType("anki.sync")
    fake_anki.sync = fake_anki_sync  # type: ignore[attr-defined]

    mod_name = "_test_addon_util"
    spec = importlib.util.spec_from_file_location(mod_name, ADDON_DIR / "util.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)

    saved = {k: sys.modules.get(k) for k in ("aqt", "anki", "anki.sync", mod_name)}
    sys.modules["aqt"] = fake_aqt
    sys.modules["anki"] = fake_anki
    sys.modules["anki.sync"] = fake_anki_sync
    sys.modules[mod_name] = mod
    try:
        spec.loader.exec_module(mod)
    finally:
        for k, v in saved.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v
    return mod, {"manager": fake_manager}


def _load_arete_module(
    fake_mw: Any,
    settings: dict[str, Any],
    warnings: list[str],
    tooltips: list[str],
    dialog_result: tuple[str, bool] = ("broken card", True),
    on_dialog_open=None,
) -> types.ModuleType:
    """Load `arete_ankiconnect/arete.py` with lightweight Qt/aqt stubs."""
    pkg_name = "_test_addon_arete_pkg"
    pkg = types.ModuleType(pkg_name)
    pkg.__path__ = [str(ADDON_DIR)]
    util_mod = types.ModuleType(f"{pkg_name}.util")
    util_mod.setting = lambda k: settings[k]  # type: ignore[attr-defined]
    pkg.util = util_mod  # type: ignore[attr-defined]

    clipboard_state: dict[str, str] = {}

    class FakeClipboard:
        def setText(self, text: str) -> None:
            clipboard_state["text"] = text

    class FakeQApplication:
        @staticmethod
        def clipboard():
            return FakeClipboard()

    class FakeQInputDialog:
        @staticmethod
        def getText(_parent, _title, _label):
            if on_dialog_open is not None:
                on_dialog_open()
            return dialog_result

    fake_aqt = types.ModuleType("aqt")
    fake_aqt.mw = fake_mw  # type: ignore[attr-defined]
    fake_aqt.gui_hooks = types.SimpleNamespace(state_did_change=[])  # type: ignore[attr-defined]

    fake_aqt_browser = types.ModuleType("aqt.browser")
    fake_aqt_browser.Browser = type("Browser", (), {})  # type: ignore[attr-defined]

    fake_aqt_qt = types.ModuleType("aqt.qt")
    fake_aqt_qt.QAction = type("QAction", (), {})  # type: ignore[attr-defined]
    fake_aqt_qt.QApplication = FakeQApplication  # type: ignore[attr-defined]
    fake_aqt_qt.QInputDialog = FakeQInputDialog  # type: ignore[attr-defined]
    fake_aqt_qt.QKeySequence = lambda seq: seq  # type: ignore[attr-defined]
    fake_aqt_qt.QMenu = type("QMenu", (), {})  # type: ignore[attr-defined]

    fake_aqt_utils = types.ModuleType("aqt.utils")
    fake_aqt_utils.showWarning = lambda msg: warnings.append(msg)  # type: ignore[attr-defined]
    fake_aqt_utils.tooltip = lambda msg: tooltips.append(msg)  # type: ignore[attr-defined]

    spec = importlib.util.spec_from_file_location(f"{pkg_name}.arete", ADDON_DIR / "arete.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    mod._clipboard_state = clipboard_state  # type: ignore[attr-defined]

    inject = {
        pkg_name: pkg,
        f"{pkg_name}.util": util_mod,
        f"{pkg_name}.arete": mod,
        "aqt": fake_aqt,
        "aqt.browser": fake_aqt_browser,
        "aqt.qt": fake_aqt_qt,
        "aqt.utils": fake_aqt_utils,
    }
    saved = {k: sys.modules.get(k) for k in inject}
    sys.modules.update(inject)
    try:
        spec.loader.exec_module(mod)
    finally:
        for k, v in saved.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v
    return mod


# ---------------------------------------------------------------------------
# web.py tests
# ---------------------------------------------------------------------------


def test_web_request_is_frozen_dataclass():
    web = _load_web_module()
    req = web.WebRequest(b"POST", {b"host": b"localhost"}, b"{}")
    assert dataclasses.is_dataclass(req)
    with pytest.raises(dataclasses.FrozenInstanceError):
        req.method = b"GET"


def test_web_parse_request_handles_no_space_and_colons_in_value():
    web = _load_web_module()
    client = web.WebClient(None, lambda _r: b"")
    body = b'{"action":"version"}'
    raw = (
        b"POST / HTTP/1.1\r\n"
        b"Host:localhost:8765\r\n"
        b"X-Custom: a: b: c\r\n" + f"Content-Length:{len(body)}\r\n\r\n".encode() + body
    )
    req, total = client.parseRequest(raw)
    assert req is not None
    assert total == len(raw)
    assert req.method == b"POST"
    assert req.headers[b"host"] == b"localhost:8765"
    assert req.headers[b"x-custom"] == b"a: b: c"
    assert req.body == body


def test_web_parse_request_rejects_bad_and_negative_content_length():
    web = _load_web_module()
    client = web.WebClient(None, lambda _r: b"")

    with pytest.raises(web._HttpParseError) as bad:
        client.parseRequest(b"POST / HTTP/1.1\r\nContent-Length: nope\r\n\r\n")
    assert bad.value.status == "400 Bad Request"

    with pytest.raises(web._HttpParseError) as neg:
        client.parseRequest(b"POST / HTTP/1.1\r\nContent-Length: -5\r\n\r\n")
    assert neg.value.status == "400 Bad Request"

    with pytest.raises(web._HttpParseError) as big:
        client.parseRequest(
            f"POST / HTTP/1.1\r\nContent-Length: {web.MAX_REQUEST_SIZE + 1}\r\n\r\n".encode()
        )
    assert big.value.status == "413 Payload Too Large"


def test_web_client_error_isolation_and_nonblocking_reads():
    web = _load_web_module()
    server = web.WebServer(lambda params: {"result": params["action"], "error": None})

    s1_a, s1_b = socket.socketpair()
    s2_a, s2_b = socket.socketpair()
    try:
        s1_a.setblocking(False)
        s2_a.setblocking(False)
        server.clients = [
            web.WebClient(s1_a, server.handlerWrapper),
            web.WebClient(s2_a, server.handlerWrapper),
        ]

        # Client 1 sends malformed Content-Length; Client 2 sends a valid JSON request.
        s1_b.sendall(b"POST / HTTP/1.1\r\nContent-Length: bad\r\n\r\n")
        body = b'{"action": "version", "version": 6}'
        s2_b.sendall(
            b"POST / HTTP/1.1\r\nContent-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body
        )

        server.advanceClients()
        assert server.clients == []

        resp1 = s1_b.recv(4096)
        resp2 = s2_b.recv(4096)
        assert b"HTTP/1.1 400 Bad Request" in resp1
        assert b"Connection: close" in resp1
        assert b"HTTP/1.1 200 OK" in resp2
        assert b'"result": "version"' in resp2
    finally:
        for sock in (s1_a, s1_b, s2_a, s2_b):
            sock.close()


def test_web_client_drains_multichunk_payload_and_closes_on_zero_send():
    web = _load_web_module()
    received_sizes: list[int] = []
    server = web.WebServer(
        lambda params: {
            "result": len(params["params"]["blob"]),
            "error": None,
        }
    )

    # 160 KiB payload (> 2 * 64 KiB RECV_SIZE) drained in a single advance() tick,
    # even when the peer immediately half-closes its write end.
    blob = "x" * (160 * 1024)
    body = json.dumps({"action": "echo", "version": 6, "params": {"blob": blob}}).encode("utf-8")
    raw = b"POST / HTTP/1.1\r\nContent-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body

    s_a, s_b = socket.socketpair()
    try:
        s_a.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 512 * 1024)
        s_b.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 512 * 1024)
        s_a.setblocking(False)
        client = web.WebClient(s_a, server.handlerWrapper)
        s_b.sendall(raw)
        s_b.shutdown(socket.SHUT_WR)
        assert client.advance() is False
        resp = b""
        while chunk := s_b.recv(4096):
            resp += chunk
        assert b"HTTP/1.1 200 OK" in resp
        assert f'"result": {len(blob)}'.encode() in resp
        received_sizes.append(len(resp))
    finally:
        s_a.close()
        s_b.close()
    assert received_sizes

    # Zero-byte send closes the client cleanly rather than spinning forever.
    closed: list[bool] = []

    class ZeroSendSock:
        def send(self, _data: bytes) -> int:
            return 0

        def close(self) -> None:
            closed.append(True)

    c = web.WebClient(ZeroSendSock(), lambda _r: b"")
    c.writeBuff = b"HTTP/1.1 200 OK\r\n\r\n"
    assert c._trySend() is False
    assert closed == [True]
    assert c.sock is None


def test_web_client_idle_timeout_closes_zombie_socket():
    web = _load_web_module()
    s_a, s_b = socket.socketpair()
    try:
        s_a.setblocking(False)
        client = web.WebClient(s_a, lambda _r: b"")
        client.lastActivity = time.monotonic() - (web.CLIENT_IDLE_TIMEOUT_S + 1.0)
        assert client.advance() is False
        assert client.sock is None
    finally:
        s_a.close()
        s_b.close()


def test_web_cors_and_origin_sanitization():
    web = _load_web_module()
    server = web.WebServer(lambda _p: {"result": "ok", "error": None})

    # Localhost and 127.0.0.1 HTTP/HTTPS with ports allowed when http://localhost is configured
    for origin in (
        b"http://localhost",
        b"https://localhost:8443",
        b"http://127.0.0.1:8765",
        b"https://127.0.0.1:8443",
    ):
        allowed, cors = server.allowOrigin(web.WebRequest(b"POST", {b"origin": origin}, b""))
        assert allowed is True
        assert cors == origin.decode()

    # Browser extensions are NOT blindly allowed by default
    for ext in (b"chrome-extension://abc", b"moz-extension://def", b"safari-web-extension://ghi"):
        allowed, _ = server.allowOrigin(web.WebRequest(b"POST", {b"origin": ext}, b""))
        assert allowed is False

    # Non-UTF-8 origin is safely denied without crashing
    allowed, _ = server.allowOrigin(web.WebRequest(b"POST", {b"origin": b"\xff\xfe"}, b""))
    assert allowed is False

    # Bare CR/LF inside Origin header is stripped from reflected ACAO on requestPermission
    req = web.WebRequest(
        b"POST",
        {b"origin": b"http://evil.test\rX-Injected: yes"},
        b'{"action": "requestPermission", "version": 6}',
    )
    resp = server.handlerWrapper(req)
    assert b"\rX-Injected" not in resp
    assert b"Access-Control-Allow-Origin: http://evil.testX-Injected: yes\r\n" in resp


def test_web_request_validation():
    web = _load_web_module()
    web._validate_request({"action": "version", "version": 6, "params": {}})
    for bad in (
        [],
        {},
        {"action": ""},
        {"action": 5},
        {"action": "version", "version": True},
        {"action": "version", "params": []},
    ):
        with pytest.raises(ValueError):
            web._validate_request(bad)


# ---------------------------------------------------------------------------
# util.py tests
# ---------------------------------------------------------------------------


def test_util_setting_handles_none_config_defaults_and_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    (tmp_path / "config.json").write_text("{}", encoding="utf-8")
    current_cfg: list[Any] = [None]
    util_mod, _ = _load_util_module(tmp_path, lambda _name: current_cfg[0])

    # None from addonManager.getConfig falls back cleanly to DEFAULT_CONFIG
    assert util_mod.setting("webBindPort") == 8765
    assert util_mod.setting("vault_root") == ""

    # Mutating a returned list does not corrupt the cache
    cors = util_mod.setting("webCorsOriginList")
    cors.append("http://mutated")
    assert "http://mutated" not in util_mod.setting("webCorsOriginList")

    # Updating meta.json changes stamp and reloads config
    current_cfg[0] = {"vault_root": "/tmp/my-vault"}
    (tmp_path / "meta.json").write_text(
        '{"config": {"vault_root": "/tmp/my-vault"}}', encoding="utf-8"
    )
    assert util_mod.setting("vault_root") == "/tmp/my-vault"

    # Env overrides & invalid port error
    monkeypatch.setenv("ANKICONNECT_BIND_PORT", "9999")
    assert util_mod.setting("webBindPort") == 9999
    monkeypatch.setenv("ANKICONNECT_BIND_PORT", "not-a-port")
    with pytest.raises(ValueError, match="ANKICONNECT_BIND_PORT"):
        util_mod.setting("webBindPort")
    monkeypatch.delenv("ANKICONNECT_BIND_PORT")

    with pytest.raises(Exception, match="setting noSuchKey not found"):
        util_mod.setting("noSuchKey")


# ---------------------------------------------------------------------------
# arete.py tests
# ---------------------------------------------------------------------------


def test_arete_report_atomic_and_refuses_corrupt_files(tmp_path: Path):
    warnings: list[str] = []
    tooltips: list[str] = []
    mod = _load_arete_module(types.SimpleNamespace(), {"vault_root": ""}, warnings, tooltips)

    reports_file = tmp_path / "reports.json"
    assert mod._append_report_atomic({"cid": 1, "note": "typo"}, str(reports_file)) is True
    assert json.loads(reports_file.read_text(encoding="utf-8")) == [{"cid": 1, "note": "typo"}]

    # Corrupt JSON is NOT overwritten
    reports_file.write_text("{not valid json", encoding="utf-8")
    assert mod._append_report_atomic({"cid": 2, "note": "x"}, str(reports_file)) is False
    assert reports_file.read_text(encoding="utf-8") == "{not valid json"
    assert warnings and "Cannot read" in warnings[-1]

    # Valid non-list JSON is NOT overwritten
    reports_file.write_text('{"unexpected": true}', encoding="utf-8")
    assert mod._append_report_atomic({"cid": 3, "note": "y"}, str(reports_file)) is False
    assert reports_file.read_text(encoding="utf-8") == '{"unexpected": true}'
    assert "does not contain a JSON list" in warnings[-1]


def test_arete_report_current_card_suspends_captured_card_even_if_reviewer_changes(tmp_path: Path):
    suspended: list[list[int]] = []
    next_calls: list[bool] = []

    class FakeNote(dict):
        def __init__(self, nid: int, src: str):
            super().__init__(_obsidian_source=src)
            self.id = nid
            self.fields = ["<b>Front question</b>"]

    card_a = types.SimpleNamespace(id=101, note=lambda: FakeNote(11, "Vault|a.md|5|arete_A"))
    card_b = types.SimpleNamespace(id=202, note=lambda: FakeNote(22, "Vault|b.md|9|arete_B"))
    reviewer = types.SimpleNamespace(card=card_a, nextCard=lambda: next_calls.append(True))
    fake_col = types.SimpleNamespace(
        sched=types.SimpleNamespace(suspend_cards=lambda cids: suspended.append(list(cids)))
    )
    fake_mw = types.SimpleNamespace(reviewer=reviewer, col=fake_col)

    def swap_card_during_dialog():
        # Simulate mw.reset() swapping reviewer.card while modal dialog is open
        reviewer.card = card_b

    warnings: list[str] = []
    tooltips: list[str] = []
    mod = _load_arete_module(
        fake_mw,
        {"vault_root": "/my/vault"},
        warnings,
        tooltips,
        dialog_result=("bad wording", True),
        on_dialog_open=swap_card_during_dialog,
    )
    mod.REPORTS_PATH = str(tmp_path / "reports.json")

    mod.report_current_card()

    assert warnings == []
    assert suspended == [[101]]  # suspended original card_a, NOT swapped card_b!
    assert next_calls == []  # did NOT advance past card_b!
    saved = json.loads((tmp_path / "reports.json").read_text(encoding="utf-8"))
    assert len(saved) == 1 and saved[0]["cid"] == 101 and saved[0]["front"] == "Front question"

    # copy_obsidian_source reads vault_root dynamically via util.setting and expands ~
    reviewer.card = card_a
    mod.copy_obsidian_source()
    assert mod._clipboard_state["text"] == f"{os.path.join('/my/vault', 'a.md')} (card: arete_A)"

    mod_tilde = _load_arete_module(fake_mw, {"vault_root": "~/Vault"}, warnings, tooltips)
    mod_tilde.copy_obsidian_source()
    assert (
        mod_tilde._clipboard_state["text"]
        == f"{os.path.join(os.path.expanduser('~/Vault'), 'a.md')} (card: arete_A)"
    )


def test_arete_open_obsidian_uri_uses_native_arete_protocol(monkeypatch):
    opened: list[str] = []

    class FakeNote(dict):
        def __init__(self, src: str):
            super().__init__(_obsidian_source=src)

    card_a = types.SimpleNamespace(
        id=101, note=lambda: FakeNote("My Vault|folder/note & card.md|12|arete_01JXYZ")
    )
    fake_mw = types.SimpleNamespace(reviewer=types.SimpleNamespace(card=card_a), col=None)
    warnings: list[str] = []
    tooltips: list[str] = []
    mod = _load_arete_module(fake_mw, {"vault_root": ""}, warnings, tooltips)
    monkeypatch.setattr(mod.webbrowser, "open", lambda uri: opened.append(uri) or True)

    mod.open_current_card_in_obsidian()
    assert warnings == []
    assert opened == [
        "obsidian://arete?vault=My%20Vault&file=folder%2Fnote%20%26%20card.md&card=arete_01JXYZ"
    ]

    opened.clear()
    assert mod.open_obsidian_uri("My Vault", "plain.md") is True
    assert opened == ["obsidian://arete?vault=My%20Vault&file=plain.md"]


# ---------------------------------------------------------------------------
# AddonHost action unit tests (real Anki 26.8.1 collection)
# ---------------------------------------------------------------------------


@pytest.fixture
def host(tmp_path: Path):
    h = AddonHost(tmp_path / "collection.anki2")
    yield h
    h.close()


def test_set_home_deck_rejects_filtered_deck_and_validates_cids(host: AddonHost):
    (_, cid_a), (_, cid_b) = _seed(host, count=2, deck="Home")
    _ok(host, "createDeck", deck="Target")
    _ok(host, "createFilteredDeck", name="Arete::Queue", cids=[cid_a])

    # Rejects filtered deck as home deck
    err = _call(host, "setHomeDeck", cards=[cid_b], deck="Arete::Queue")
    assert err["error"] is not None and "filtered deck" in err["error"]

    # Rejects non-int and missing card IDs
    assert _call(host, "setHomeDeck", cards=["not-int"], deck="Target")["error"] is not None
    assert _call(host, "setHomeDeck", cards=[999999999], deck="Target")["error"] is not None

    # Moves normal card & updates queued card's odid without removing from filtered deck
    refreshes: list[bool] = []
    host._addon.scheduleRefresh = lambda: refreshes.append(True)
    _ok(host, "setHomeDeck", cards=[cid_a, cid_b], deck="Target")
    assert len(refreshes) == 1
    assert _ok(host, "getHomeDecks", cards=[cid_a, cid_b]) == [
        {"homeDeck": "Target", "filteredDeck": "Arete::Queue", "ord": 0},
        {"homeDeck": "Target", "filteredDeck": None, "ord": 0},
    ]

    # No-op move (already in Target) does not trigger scheduleRefresh
    refreshes.clear()
    _ok(host, "setHomeDeck", cards=[cid_a, cid_b], deck="Target")
    assert refreshes == []


def test_set_home_deck_notes_files_all_current_cards_of_note(host: AddonHost):
    _ok(host, "createDeck", deck="Home")
    _ok(host, "createDeck", deck="Target")
    nid = _ok(
        host,
        "addNote",
        note={"deckName": "Home", "modelName": "Cloze", "fields": {"Text": "{{c1::a}}"}},
    )
    [cid1] = _ok(host, "notesInfo", notes=[nid])[0]["cards"]
    _ok(
        host,
        "updateNoteFields",
        note={"id": nid, "fields": {"Text": "{{c1::a}} and {{c2::b}}"}},
    )
    cids = _ok(host, "notesInfo", notes=[nid])[0]["cards"]
    assert len(cids) == 2

    # Passing stale cards=[cid1] alongside notes=[nid] files the newly created card too.
    _ok(host, "setHomeDeck", cards=[cid1], deck="Target", notes=[nid])
    homes = _ok(host, "getHomeDecks", cards=cids)
    assert [h["homeDeck"] for h in homes] == ["Target", "Target"]

    # Rejects invalid note IDs in notes parameter.
    assert _call(host, "setHomeDeck", cards=[], deck="Target", notes=["bad"])["error"] is not None


def test_get_model_info_returns_canonical_name(host: AddonHost):
    info = _ok(host, "getModelInfo", models=["basic", "CLOZE", "NoSuchModel"])
    assert info["basic"]["name"] == "Basic"
    assert info["basic"]["type"] == 0
    assert info["CLOZE"]["name"] == "Cloze"
    assert info["CLOZE"]["type"] == 1
    assert info["NoSuchModel"] is None


def test_suspend_does_not_skip_elements_on_mutation(host: AddonHost):
    (_, cid_a), (_, cid_b) = _seed(host, count=2)
    # Duplicate CIDs must not crash Anki's scheduler with a UNIQUE constraint error
    assert _ok(host, "suspend", cards=[cid_a, cid_a, cid_b]) is True
    # Both already suspended -> must return False (previously returned True due to list.remove!)
    assert _ok(host, "suspend", cards=[cid_a, cid_b]) is False
    # Missing card right after an already-suspended card must still raise NotFoundError!
    missing = _call(host, "suspend", cards=[cid_a, 9999999999])
    assert missing["error"] == "Card was not found: 9999999999"
    # Wire contract preserved: unsuspend returns None while still unsuspending (incl. duplicates)
    assert _ok(host, "unsuspend", cards=[cid_a, cid_a, cid_b]) is None
    assert _ok(host, "areSuspended", cards=[cid_a, cid_b]) == [False, False]


def test_add_note_cleans_up_zero_card_orphan(host: AddonHost):
    before = host.col.db.scalar("select count() from notes")

    # Simulate a note whose templates produce 0 cards after col.add_note persists the note row.
    real_add_note = host.col.add_note

    def add_note_zero_cards(note, deck_id):
        res = real_add_note(note, deck_id)
        host.col.db.execute("delete from cards where nid = ?", note.id)
        return res

    host.col.add_note = add_note_zero_cards  # type: ignore[method-assign]
    try:
        reply = _call(
            host,
            "addNote",
            note={
                "deckName": "Default",
                "modelName": "Basic",
                "fields": {"Front": "orphan q", "Back": "orphan a"},
            },
        )
    finally:
        host.col.add_note = real_add_note  # type: ignore[method-assign]

    assert reply["error"] is not None and "empty question" in reply["error"]
    assert host.col.db.scalar("select count() from notes") == before


def test_insert_reviews_parameterized_and_get_reviews_supports_optional_data_column(
    host: AddonHost,
):
    (_, cid_a), _ = _seed(host, count=2)

    # SQL injection payload is rejected
    bad = _call(
        host,
        "insertReviews",
        reviews=[[1, cid_a, 0, 3, 1, 0, 2500, 1000, "0); DROP TABLE notes;--"]],
    )
    assert bad["error"] is not None
    assert _call(host, "insertReviews", reviews=[[1, 2, 3]])["error"] is not None

    # Valid 9-int review row inserts cleanly and is returned by getReviewsOfCards
    _ok(host, "insertReviews", reviews=[[1700000000000, cid_a, -1, 3, 1, 0, 2500, 4200, 0]])
    reviews = _ok(host, "getReviewsOfCards", cards=[cid_a])
    assert len(reviews[cid_a]) == 1
    assert reviews[cid_a][0]["time"] == 4200
    assert "data" not in reviews[cid_a][0]

    # When revlog has a `data` column, getReviewsOfCards includes it consistently
    host.col.db.execute("alter table revlog add column data text not null default ''")
    host.col.db.execute("update revlog set data = '{\"s\":1.5}' where id = 1700000000000")
    reviews_with_data = _ok(host, "getReviewsOfCards", cards=[cid_a])
    assert reviews_with_data[cid_a][0]["data"] == '{"s":1.5}'


def test_media_actions_block_path_traversal(
    host: AddonHost, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    addon_util = host._addon.handler.__globals__["util"]

    # Bad filenames rejected
    assert (
        _call(host, "storeMediaFile", filename="../evil.txt", data=base64.b64encode(b"x").decode())[
            "error"
        ]
        is not None
    )
    assert _call(host, "deleteMediaFile", filename="../evil.txt")["error"] is not None

    # Arbitrary path outside allowed roots (including /tmp!) and `..` traversal rejected
    assert _call(host, "storeMediaFile", filename="ok.txt", path="/etc/passwd")["error"] is not None
    assert (
        _call(host, "storeMediaFile", filename="ok.txt", path=str(tmp_path / ".." / "x"))["error"]
        is not None
    )
    tmp_file = tmp_path / "in_tmp.txt"
    tmp_file.write_bytes(b"tmp")
    assert _call(host, "storeMediaFile", filename="ok.txt", path=str(tmp_file))["error"] is not None

    # Overly broad vault_root (/ or $HOME) must be ignored and still refuse reads.
    vault = tmp_path / "vault"
    vault.mkdir()
    sample = vault / "sample.txt"
    sample.write_bytes(b"hello")
    for broad in ("/", str(Path.home())):
        monkeypatch.setattr(
            addon_util, "setting", lambda k, b=broad: b if k == "vault_root" else None
        )
        assert (
            _call(host, "storeMediaFile", filename="ok.txt", path=str(sample))["error"] is not None
        )

    # Configured vault_root allows regular vault files, incl. `..` inside filename
    monkeypatch.setattr(addon_util, "setting", lambda k: str(vault) if k == "vault_root" else None)
    assert _ok(host, "storeMediaFile", filename="a..b.png", path=str(sample)) == "a..b.png"
    assert _ok(host, "getMediaFilesNames", pattern="a..b.png") == ["a..b.png"]
    assert _ok(host, "retrieveMediaFile", filename="..") is False
    assert _ok(host, "retrieveMediaFile", filename=".") is False

    # Dot-directories (.obsidian, .git) and hidden dotfiles (.env) inside vault_root are blocked
    (vault / ".obsidian").mkdir()
    (vault / ".obsidian" / "secret.json").write_text("{}", encoding="utf-8")
    (vault / ".git").mkdir()
    (vault / ".git" / "config").write_text("[core]", encoding="utf-8")
    (vault / ".env").write_text("TOKEN=1", encoding="utf-8")
    for hidden in (
        vault / ".obsidian" / "secret.json",
        vault / ".git" / "config",
        vault / ".env",
    ):
        assert (
            _call(host, "storeMediaFile", filename="h.txt", path=str(hidden))["error"] is not None
        )

    # Size cap enforced for local path reads and base64 data
    monkeypatch.setattr(addon_util, "MAX_MEDIA_BYTES", 4)
    assert _call(host, "storeMediaFile", filename="big.txt", path=str(sample))["error"] is not None
    assert (
        _call(
            host,
            "storeMediaFile",
            filename="big.txt",
            data=base64.b64encode(b"12345").decode(),
        )["error"]
        is not None
    )

    # Pattern traversal rejected
    assert _call(host, "getMediaFilesNames", pattern="..")["error"] is not None
    assert _call(host, "getMediaFilesNames", pattern="../../etc/*")["error"] is not None
    assert _call(host, "getMediaFilesNames", pattern="/etc/*")["error"] is not None


def test_create_filtered_deck_validation_and_learning_card_safety(host: AddonHost):
    (_, cid_a), (_, cid_b) = _seed(host, count=2)
    assert _call(host, "createFilteredDeck", name="Q", cids=["1 OR is:due"])["error"] is not None
    assert _call(host, "createFilteredDeck", name="Q", cids=[True])["error"] is not None

    # Make cid_a look like an intraday learning card (queue=1, due=unix timestamp)
    card_a = host.col.get_card(cid_a)
    card_a.type = 1
    card_a.queue = 1
    card_a.due = 1800000000
    host.col.update_card(card_a, skip_undo_entry=True)

    did = _ok(host, "createFilteredDeck", name="Arete::Queue", cids=[cid_a, cid_b])
    assert isinstance(did, int)
    after_a = host.col.get_card(cid_a)
    after_b = host.col.get_card(cid_b)
    if after_a.did == did and after_a.queue == 1:
        assert after_a.due != -200_000
    assert after_b.did == did and after_b.due == -199_999


def test_create_filtered_deck_review_scheduling_and_over_1000_cids(host: AddonHost):
    (_, cid_a), (_, cid_b), (_, cid_c) = _seed(host, count=3)
    host.col.crt -= 100 * 86400
    for cid, orig_due in ((cid_a, 50), (cid_b, 80), (cid_c, 0)):
        c = host.col.get_card(cid)
        c.type, c.queue, c.due, c.ivl = 2, 2, orig_due, 10
        host.col.update_card(c, skip_undo_entry=True)

    did = _ok(host, "createFilteredDeck", name="Arete::Queue", cids=[cid_b, cid_a, cid_c])
    host.col.decks.select(did)
    assert host.col.sched.counts() == (0, 0, 3)
    queued = [item.card.id for item in host.col.sched.get_queued_cards(fetch_limit=10).cards]
    assert queued[:2] == [cid_b, cid_a]

    host.col.sched.empty_filtered_deck(did)
    assert [host.col.get_card(c).due for c in (cid_a, cid_b, cid_c)] == [50, 80, 0]

    # > 1000 CIDs must use `cid:1,2,...` and not hit SQLite expression depth limit
    many = [cid_a, cid_b] + [900_000_000 + i for i in range(1050)]
    did_big = _ok(host, "createFilteredDeck", name="Arete::Queue", cids=many, reschedule=False)
    assert isinstance(did_big, int)
    host.col.decks.select(did_big)
    assert host.col.sched.counts() == (0, 0, 2)


def test_refresh_called_for_delete_retype_and_model_field_add(host: AddonHost):
    (nid_a, _), _ = _seed(host, count=2)
    refreshes: list[bool] = []
    host._addon.scheduleRefresh = lambda: refreshes.append(True)

    # modelFieldAdd refreshes only when modified
    _ok(host, "modelFieldAdd", modelName="Basic", fieldName="Front")
    assert refreshes == []
    _ok(host, "modelFieldAdd", modelName="Basic", fieldName="_obsidian_source")
    assert len(refreshes) == 1

    # changeNoteType validates empty / length, short-circuits same-model no-op, refreshes on change
    assert (
        _call(host, "changeNoteType", notes=[], modelName="Basic", newFields=[0, 1, 2])["error"]
        is not None
    )
    assert (
        _call(host, "changeNoteType", notes=[nid_a], modelName="Basic", newFields=[0])["error"]
        is not None
    )
    refreshes.clear()
    assert (
        _ok(host, "changeNoteType", notes=[nid_a], modelName="Basic", newFields=[0, 1, 2]) is True
    )
    assert refreshes == []

    _ok(
        host,
        "createModel",
        modelName="Basic2",
        inOrderFields=["Front", "Back", "_obsidian_source"],
        cardTemplates=[{"Front": "{{Front}}", "Back": "{{Back}}"}],
    )
    refreshes.clear()
    assert (
        _ok(host, "changeNoteType", notes=[nid_a], modelName="Basic2", newFields=[0, 1, 2]) is True
    )
    assert len(refreshes) == 1

    # deleteNotes triggers scheduleRefresh
    refreshes.clear()
    _ok(host, "deleteNotes", notes=[nid_a])
    assert len(refreshes) == 1


def test_fixed_upstream_actions_and_edge_cases(host: AddonHost):
    (_, cid_a), (_, cid_b) = _seed(host, count=2)

    # saveDeckConfig, setDeckConfigId, and removeDeckConfigId (incl. string configId) work on 26.8.1
    cfg = _ok(host, "getDeckConfig", deck="Default")
    assert _ok(host, "saveDeckConfig", config=cfg) is True
    cloned_id = _ok(host, "cloneDeckConfigId", name="Custom")
    _ok(host, "createDeck", deck="DeckA")
    assert _ok(host, "setDeckConfigId", decks=["DeckA"], configId=cloned_id) is True
    assert _ok(host, "getDeckConfig", deck="DeckA")["id"] == cloned_id
    removable_id = _ok(host, "cloneDeckConfigId", name="Removable")
    assert _ok(host, "removeDeckConfigId", configId=str(removable_id)) is True

    # modelTemplateAdd saves updates when template already exists
    _ok(
        host,
        "modelTemplateAdd",
        modelName="Basic",
        template={"Name": "Card 1", "Front": "{{Front}} updated", "Back": "{{Back}}"},
    )
    assert _ok(host, "modelTemplates", modelName="Basic")["Card 1"]["Front"] == "{{Front}} updated"

    # apiReflect skips non-string entries without crashing
    reflected = _ok(host, "apiReflect", scopes=["actions"], actions=["version", 123, None])
    assert reflected == {"scopes": ["actions"], "actions": ["version"]}

    # getDecks ignores missing card IDs; getHomeDecks handles unhashable items
    assert _ok(host, "getDecks", cards=[cid_a, 9999999999]) == {"Default": [cid_a]}
    assert _ok(host, "getHomeDecks", cards=[cid_a, ["unhashable"]]) == [
        {"homeDeck": "Default", "filteredDeck": None, "ord": 0},
        None,
    ]

    # getFSRSStats handles invalid CIDs per-item without aborting batch
    fsrs = _ok(host, "getFSRSStats", cards=["bad", cid_a])
    assert "error" in fsrs[0] and fsrs[1]["cardId"] == cid_a

    # areDue & getIntervals do not crash on non-new card with empty revlog
    card_b = host.col.get_card(cid_b)
    card_b.type = 2
    card_b.queue = 2
    host.col.update_card(card_b, skip_undo_entry=True)
    assert isinstance(_ok(host, "areDue", cards=[cid_b])[0], bool)
    assert _ok(host, "getIntervals", cards=[cid_b]) == [0]

    # forgetCards & relearnCards run cleanly via Anki 26 APIs
    _ok(host, "relearnCards", cards=[cid_b])
    assert host.col.get_card(cid_b).queue == 1
    _ok(host, "forgetCards", cards=[cid_b])
    assert host.col.get_card(cid_b).queue == 0


def test_get_fsrs_stats_returns_fsrs6_fields(host: AddonHost):
    (_, cid_a), (_, cid_b) = _seed(host, count=2)
    host.col.db.execute(
        "update cards set data = ? where id = ?",
        '{"s":5.25,"d":4.5,"dr":0.9,"decay":0.1542,"lrt":1700000000}',
        cid_a,
    )

    stats = _ok(host, "getFSRSStats", cards=[cid_a, cid_b, "bad"])
    assert stats[0]["cardId"] == cid_a
    assert stats[0]["difficulty"] == pytest.approx(4.5)
    assert stats[0]["stability"] == pytest.approx(5.25)
    assert stats[0]["decay"] == pytest.approx(0.1542, rel=1e-4)
    assert stats[0]["desired_retention"] == pytest.approx(0.9, rel=1e-4)
    assert stats[0]["last_review_time"] == 1700000000

    assert stats[1] == {
        "cardId": cid_b,
        "difficulty": None,
        "stability": None,
        "decay": None,
        "desired_retention": None,
        "last_review_time": None,
    }
    assert "error" in stats[2]
    assert stats[2]["decay"] is None
    assert stats[2]["desired_retention"] is None
    assert stats[2]["last_review_time"] is None


def test_export_and_import_package_use_anki_26_native_api(
    host: AddonHost, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _seed(host, count=1, deck="ExportMe")
    apkg = tmp_path / "export.apkg"

    # Disabled by default when neither apiKey nor allowPackageFileAccess is set.
    assert "disabled" in _call(host, "exportPackage", deck="ExportMe", path=str(apkg))["error"]
    assert "disabled" in _call(host, "importPackage", path=str(apkg))["error"]
    assert "disabled" in _call(host, "guiImportFile", path=str(apkg))["error"]

    # Opt in via allowPackageFileAccess=True.
    addon_util = host._addon.handler.__globals__["util"]
    monkeypatch.setattr(
        addon_util, "setting", lambda k: True if k == "allowPackageFileAccess" else None
    )

    # Rejects non-.apkg/.colpkg extensions, traversal, and symlinks.
    assert (
        _call(host, "exportPackage", deck="ExportMe", path=str(tmp_path / "evil.txt"))["error"]
        is not None
    )
    assert (
        _call(host, "exportPackage", deck="ExportMe", path=str(tmp_path / ".." / "x.apkg"))["error"]
        is not None
    )
    link = tmp_path / "link.apkg"
    link.symlink_to(tmp_path / "target.apkg")
    assert _call(host, "exportPackage", deck="ExportMe", path=str(link))["error"] is not None

    assert _ok(host, "exportPackage", deck="NoSuchDeck", path=str(apkg)) is False
    assert _ok(host, "exportPackage", deck="ExportMe", path=str(apkg), includeSched=False) is True
    assert apkg.is_file() and apkg.stat().st_size > 0

    # Refuses to overwrite an existing file on export.
    overwrite = _call(host, "exportPackage", deck="ExportMe", path=str(apkg))
    assert overwrite["error"] is not None and "overwrite" in overwrite["error"]

    dest = AddonHost(tmp_path / "dest.anki2")
    try:
        refreshes: list[bool] = []
        dest._addon.scheduleRefresh = lambda: refreshes.append(True)
        assert _ok(dest, "importPackage", path=str(apkg)) is True
        assert len(refreshes) == 1
        assert dest.col.note_count() == 1
    finally:
        dest.close()

    # Also allowed when apiKey is configured and supplied on the request.
    apkg2 = tmp_path / "export2.apkg"
    monkeypatch.setattr(addon_util, "setting", lambda k: "pkg-secret" if k == "apiKey" else False)
    reply = host._addon.handler(
        {
            "action": "exportPackage",
            "version": 6,
            "key": "pkg-secret",
            "params": {"deck": "ExportMe", "path": str(apkg2)},
        }
    )
    assert reply == {"result": True, "error": None}
    assert apkg2.is_file()


def test_parse_anki_version_handles_prerelease_suffixes():
    import re as re_mod

    ns = load_addon_names("__init__.py", ["_parse_anki_version"], {"re": re_mod})
    parse = ns["_parse_anki_version"]
    assert parse("26.8.1") == (26, 8, 1)
    assert parse("26.8.1rc1") == (26, 8, 1)
    assert parse("26.8.1-beta2") == (26, 8, 1)


def test_action_count_preserved(host: AddonHost):
    assert len(host._addon.actions) == 116


def test_card_id_sql_and_query_injection_rejected(host: AddonHost):
    (nid_a, cid_a), (_, cid_b) = _seed(host, count=2, deck="Home")
    _ok(host, "createDeck", deck="Moved")

    for bad_cards in (
        ["1) OR 1=1 --"],
        ["1) UNION SELECT id FROM notes --"],
        [True],
        [cid_a, "2"],
        "not-a-list",
    ):
        for action, extra in (
            ("cardsToNotes", {}),
            ("changeDeck", {"deck": "Moved"}),
            ("relearnCards", {}),
            ("areDue", {}),
            ("getIntervals", {}),
        ):
            reply = _call(host, action, cards=bad_cards, **extra)
            assert reply["error"] is not None, f"{action} accepted {bad_cards!r}"

    # Valid changeDeck removes cards from filtered decks and moves via col.set_deck
    _ok(host, "createFilteredDeck", name="Arete::Queue", cids=[cid_a])
    _ok(host, "changeDeck", cards=[cid_a, cid_b], deck="Moved")
    assert _ok(host, "getHomeDecks", cards=[cid_a, cid_b]) == [
        {"homeDeck": "Moved", "filteredDeck": None, "ord": 0},
        {"homeDeck": "Moved", "filteredDeck": None, "ord": 0},
    ]
    assert _ok(host, "cardsToNotes", cards=[cid_a]) == [nid_a]
    assert _ok(host, "cardsToNotes", cards=[]) == []


def test_change_note_type_guards_card_loss_and_validates_inputs(host: AddonHost):
    # Create a Cloze note with only {{c2::...}} (single card at ord=1)
    nid = _ok(
        host,
        "addNote",
        note={
            "deckName": "Default",
            "modelName": "Cloze",
            "fields": {"Text": "Only {{c2::second}}", "Back Extra": "x"},
            "tags": [],
        },
    )
    cid = host.col.card_ids_of_note(nid)[0]
    assert _ok(host, "getHomeDecks", cards=[cid]) == [
        {"homeDeck": "Default", "filteredDeck": None, "ord": 1}
    ]

    # Direct changeNoteType to Basic (1 template) refuses because ord=1 would be deleted
    err = _call(host, "changeNoteType", notes=[nid], modelName="Basic", newFields=[0, 1])
    assert err["error"] is not None and "would delete existing cards" in err["error"]

    # Invalid newFields bounds and bad input types are rejected
    assert _call(host, "changeNoteType", notes="123", modelName="Basic", newFields=[0, 1])["error"]
    assert _call(host, "changeNoteType", notes=[True], modelName="Basic", newFields=[0, 1])["error"]
    assert _call(host, "changeNoteType", notes=[nid], modelName="Cloze", newFields=[99, 0])["error"]
    assert _call(host, "changeNoteType", notes=[nid], modelName="Cloze", newFields=[-2, 0])["error"]
    assert _call(host, "changeNoteType", notes=[nid], modelName="Cloze", newFields=[True, 0])[
        "error"
    ]


def test_web_advance_clients_reentrancy_preserves_reply_and_new_clients():
    web = _load_web_module()
    c1_a, c1_b = socket.socketpair()
    c2_a, c2_b = socket.socketpair()
    try:
        c1_a.setblocking(False)
        c2_a.setblocking(False)
        server: Any = None

        def handler(params: dict[str, Any]) -> dict[str, Any]:
            if params["action"] == "requestPermission":
                # Simulate >10s modal dialog with multiple nested 25ms ticks and a new client.
                c1.lastActivity = time.monotonic() - (web.CLIENT_IDLE_TIMEOUT_S + 5.0)
                server.advanceClients()
                server.clients.append(web.WebClient(c2_a, server.handlerWrapper))
                server.advanceClients()
                return {"result": {"permission": "granted"}, "error": None}
            return {"result": "pong", "error": None}

        server = web.WebServer(handler)
        c1 = web.WebClient(c1_a, server.handlerWrapper)
        server.clients = [c1]

        body1 = b'{"action": "requestPermission", "version": 6}'
        c1_b.sendall(
            b"POST / HTTP/1.1\r\nContent-Length: " + str(len(body1)).encode() + b"\r\n\r\n" + body1
        )
        # C2 sends partial headers while modal is open
        body2 = b'{"action": "ping", "version": 6}'
        req2 = (
            b"POST / HTTP/1.1\r\nContent-Length: " + str(len(body2)).encode() + b"\r\n\r\n" + body2
        )
        c2_b.sendall(req2[:15])

        server.advanceClients()

        # C1 got its full 200 OK response instead of being timed out mid-modal
        resp1 = c1_b.recv(4096)
        assert b"HTTP/1.1 200 OK" in resp1
        assert b'"permission": "granted"' in resp1

        # C2 was NOT orphaned when outer advanceClients returned, and still completes cleanly
        assert len(server.clients) == 1
        c2_b.sendall(req2[15:])
        server.advanceClients()
        assert server.clients == []
        resp2 = c2_b.recv(4096)
        assert b"HTTP/1.1 200 OK" in resp2
        assert b'"result": "pong"' in resp2
    finally:
        for sock in (c1_a, c1_b, c2_a, c2_b):
            sock.close()


def test_web_options_private_network_and_localhost_port_validation():
    web = _load_web_module()
    server = web.WebServer(lambda _p: {"result": "ok", "error": None})

    # Disallowed OPTIONS must not emit Access-Control-Allow-Private-Network
    evil_opt = web.WebRequest(
        b"OPTIONS",
        {b"origin": b"https://evil.example", b"access-control-request-private-network": b"true"},
        b"",
    )
    resp_evil = server.handlerWrapper(evil_opt)
    assert b"Access-Control-Allow-Private-Network" not in resp_evil

    # Allowed OPTIONS keeps Access-Control-Allow-Private-Network
    ok_opt = web.WebRequest(
        b"OPTIONS",
        {b"origin": b"http://localhost:8765", b"access-control-request-private-network": b"true"},
        b"",
    )
    resp_ok = server.handlerWrapper(ok_opt)
    assert b"Access-Control-Allow-Private-Network: true\r\n" in resp_ok

    # Non-numeric or out-of-range port suffixes on localhost/127.0.0.1 are rejected
    for bad_origin in (
        b"http://localhost:80.evil.com",
        b"http://localhost:@evil.com",
        b"http://localhost:abc",
        b"http://localhost:0",
        b"http://localhost:99999",
        b"http://127.0.0.1:evil",
    ):
        allowed, _ = server.allowOrigin(web.WebRequest(b"POST", {b"origin": bad_origin}, b""))
        assert allowed is False, f"unexpectedly allowed {bad_origin!r}"


def test_delete_decks_parent_and_child_does_not_resurrect_parent(host: AddonHost):
    _ok(host, "createDeck", deck="Parent")
    _ok(host, "createDeck", deck="Parent::Child")

    assert _call(host, "deleteDecks", decks=["Parent"], cardsToo=False)["error"] is not None
    _ok(host, "deleteDecks", decks=["Parent", "Parent::Child"], cardsToo=True)

    names = _ok(host, "deckNames")
    assert "Parent" not in names
    assert "Parent::Child" not in names


def test_readonly_deck_queries_do_not_create_ghost_decks(host: AddonHost):
    before = set(_ok(host, "deckNames"))
    assert _ok(host, "cardReviews", deck="NoSuchReviewsDeck", startID=0) == []
    assert _ok(host, "getLatestReviewID", deck="NoSuchLatestDeck") == 0
    assert _ok(host, "getDeckStats", decks=["NoSuchStatsDeck"]) == {}
    assert set(_ok(host, "deckNames")) == before


def test_retrieve_media_file_strips_illegal_chars_blocks_symlinks_and_glob_brackets(
    host: AddonHost, tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    payload = b"hello media"
    _ok(host, "storeMediaFile", filename="sample.txt", data=base64.b64encode(payload).decode())

    # Illegal characters are stripped matching Anki's _illegalCharReg, without deprecation warning
    assert _ok(host, "retrieveMediaFile", filename='sam*p?l:e".txt') == base64.b64encode(
        payload
    ).decode("ascii")
    assert "deprecated" not in capsys.readouterr().out.lower()
    assert _ok(host, "retrieveMediaFile", filename=123) is False
    assert _ok(host, "retrieveMediaFile", filename="missing.txt") is False

    # Symlink inside collection.media pointing outside media_dir is refused with False
    outside = tmp_path / "secret.txt"
    outside.write_text("top-secret", encoding="utf-8")
    media_dir = Path(host.col.media.dir())
    escape_link = media_dir / "escape.txt"
    escape_link.symlink_to(outside)
    assert _ok(host, "retrieveMediaFile", filename="escape.txt") is False
    assert "escape.txt" not in _ok(host, "getMediaFilesNames", pattern="*")

    # getMediaFilesNames works even when media_dir path contains glob metacharacters like [1]
    bracket_dir = tmp_path / "anki [1]" / "collection.media"
    bracket_dir.mkdir(parents=True)
    (bracket_dir / "pic.png").write_bytes(b"png")
    orig_dir = host.col.media.dir
    host.col.media.dir = lambda: str(bracket_dir)  # type: ignore[method-assign]
    try:
        assert _ok(host, "getMediaFilesNames", pattern="*.png") == ["pic.png"]
    finally:
        host.col.media.dir = orig_dir  # type: ignore[method-assign]


def test_util_download_closes_http_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    (tmp_path / "config.json").write_text("{}", encoding="utf-8")
    util_mod, _ = _load_util_module(tmp_path, lambda _name: {})
    closed: list[bool] = []

    class FakeClient:
        timeout = 0.0

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            closed.append(True)

        def get(self, _url: str):
            return types.SimpleNamespace(status_code=200)

        def stream_content(self, _resp):
            return b"payload"

    util_mod.anki.sync.AnkiRequestsClient = FakeClient  # type: ignore[attr-defined]
    monkeypatch.setattr(
        util_mod.socket,
        "getaddrinfo",
        lambda _host, _port, **_kw: [(0, 0, 0, "", ("93.184.216.34", 443))],
    )
    assert util_mod.download("https://example.test/a.png") == b"payload"
    assert closed == [True]


def test_util_download_blocks_ssrf_redirects_and_oversized_payloads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    (tmp_path / "config.json").write_text("{}", encoding="utf-8")
    util_mod, _ = _load_util_module(tmp_path, lambda _name: {})

    # Disallowed schemes and non-public IP literals are rejected before any HTTP request.
    for bad_url in (
        "file:///etc/passwd",
        "ftp://93.184.216.34/a.png",
        "http://127.0.0.1:8765/",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/internal",
        "http://[::1]:8765/",
        "http://[::ffff:127.0.0.1]/",
    ):
        with pytest.raises(Exception, match="unsupported URL scheme|non-public"):
            util_mod.download(bad_url)

    # Hostname resolving to a private IP is rejected.
    monkeypatch.setattr(
        util_mod.socket,
        "getaddrinfo",
        lambda host, _port, **_kw: [
            (0, 0, 0, "", ("127.0.0.1" if host == "rebind.test" else "93.184.216.34", 443))
        ],
    )
    with pytest.raises(Exception, match="non-public"):
        util_mod.download("https://rebind.test/secret.png")

    # Redirect from a public URL to localhost is blocked.
    class RedirectClient:
        timeout = 0.0
        verify = True

        class _Session:
            def get(self, url: str, **_kw):
                if "start.test" in url:
                    return types.SimpleNamespace(
                        status_code=302,
                        headers={"Location": "http://127.0.0.1:8765/"},
                        close=lambda: None,
                    )
                raise AssertionError(f"should never fetch redirected private URL: {url}")

        session = _Session()

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return None

    util_mod.anki.sync.AnkiRequestsClient = RedirectClient  # type: ignore[attr-defined]
    with pytest.raises(Exception, match="non-public"):
        util_mod.download("https://start.test/img.png")

    # Oversized streamed response is aborted at MAX_MEDIA_BYTES.
    util_mod.MAX_MEDIA_BYTES = 10

    class OversizeClient:
        timeout = 0.0
        verify = True

        class _Session:
            def get(self, _url: str, **_kw):
                return types.SimpleNamespace(
                    status_code=200,
                    headers={},
                    iter_content=lambda chunk_size=65536: [b"123456", b"789012"],
                )

        session = _Session()

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return None

    util_mod.anki.sync.AnkiRequestsClient = OversizeClient  # type: ignore[attr-defined]
    with pytest.raises(Exception, match="exceeds"):
        util_mod.download("https://93.184.216.34/huge.png")


@pytest.mark.asyncio
async def test_api_key_auth_enforced_and_empty_string_treated_as_unset(
    tmp_path: Path, host: AddonHost, monkeypatch: pytest.MonkeyPatch
):
    from arete.infrastructure.adapters.anki_connect_client import (
        AnkiConnectAuthError,
        AnkiConnectClient,
    )

    # Empty string apiKey in config.json must behave identically to null (disabled).
    (tmp_path / "config.json").write_text('{"apiKey": ""}', encoding="utf-8")
    util_mod, _ = _load_util_module(tmp_path, lambda _name: {"apiKey": ""})
    assert util_mod.setting("apiKey") is None

    # Enforce apiKey="secret-key" on the real add-on handler.
    addon_util = host._addon.handler.__globals__["util"]
    monkeypatch.setattr(
        addon_util,
        "setting",
        lambda key: 6 if key == "apiVersion" else "secret-key" if key == "apiKey" else None,
    )

    # Missing, wrong, or non-string keys are rejected.
    assert "api key" in host._addon.handler({"action": "version", "version": 6})["error"]
    assert (
        "api key"
        in host._addon.handler({"action": "version", "version": 6, "key": "wrong"})["error"]
    )
    assert (
        "api key" in host._addon.handler({"action": "version", "version": 6, "key": 123})["error"]
    )

    # Client without key raises AnkiConnectAuthError on is_responsive().
    unauth = AnkiConnectClient(url="http://addon-host:8765")
    unauth._http_request = host.http  # type: ignore[method-assign]
    with pytest.raises(AnkiConnectAuthError):
        await unauth.is_responsive()

    # Client with matching key passes is_responsive(), invoke(), and multi send_writes().
    authed = AnkiConnectClient(url="http://addon-host:8765", api_key="secret-key")
    authed._http_request = host.http  # type: ignore[method-assign]
    assert await authed.is_responsive() is True
    assert await authed.invoke("version") == 6
    results = await authed.send_writes(
        [("createDeck", {"deck": "AuthA"}), ("createDeck", {"deck": "AuthB"})],
        results=True,
    )
    assert all(not isinstance(r, Exception) for r in results)


def test_mutations_preserve_prior_undo_stack_and_merge_multi_step_ops(host: AddonHost):
    (nid_a, cid_a), (nid_b, cid_b) = _seed(host, count=2, deck="Home")
    _ok(host, "createDeck", deck="Target")

    def assert_preserves_undo(label: str, fn):
        host.col.add_custom_undo_entry(f"Prior {label}")
        assert host.col.undo_status().undo == f"Prior {label}"
        fn()
        assert host.col.undo_status().undo, f"{label} wiped Anki undo history"
        host.col.undo()
        assert host.col.undo_status().undo == f"Prior {label}", (
            f"undoing {label} did not return to prior user undo entry"
        )

    assert_preserves_undo(
        "updateNoteFields",
        lambda: _ok(host, "updateNoteFields", note={"id": nid_a, "fields": {"Front": "Edited Q"}}),
    )
    assert_preserves_undo(
        "setEaseFactors",
        lambda: _ok(host, "setEaseFactors", cards=[cid_a], easeFactors=[2600]),
    )
    assert_preserves_undo(
        "setSpecificValueOfCard",
        lambda: _ok(
            host,
            "setSpecificValueOfCard",
            card=cid_a,
            keys=["factor"],
            newValues=[2700],
        ),
    )
    assert_preserves_undo(
        "relearnCards",
        lambda: _ok(host, "relearnCards", cards=[cid_a]),
    )
    assert_preserves_undo(
        "createFilteredDeck",
        lambda: _ok(host, "createFilteredDeck", name="Arete::Queue", cids=[cid_a, cid_b]),
    )

    # Queue cid_a so setHomeDeck touches both queued (odid) and loose (did) cards atomically.
    _ok(host, "createFilteredDeck", name="Arete::Queue", cids=[cid_a])
    assert_preserves_undo(
        "setHomeDeck",
        lambda: _ok(host, "setHomeDeck", cards=[cid_a, cid_b], deck="Target"),
    )


def test_tier3_refresh_and_validation_hygiene(host: AddonHost):
    (nid_a, cid_a), _ = _seed(host, count=2)
    refreshes: list[bool] = []
    host._addon.scheduleRefresh = lambda: refreshes.append(True)

    # setEaseFactors validates length and schedules refresh
    assert _call(host, "setEaseFactors", cards=[cid_a], easeFactors=[])["error"] is not None
    assert _ok(host, "setEaseFactors", cards=[cid_a], easeFactors=[2600]) == [True]
    assert len(refreshes) == 1

    refreshes.clear()
    assert _ok(host, "setSpecificValueOfCard", card=cid_a, keys=["factor"], newValues=[2700]) == [
        True
    ]
    assert len(refreshes) == 1

    refreshes.clear()
    assert _ok(host, "answerCards", answers=[{"cardId": cid_a, "ease": 3}]) == [True]
    assert len(refreshes) == 1

    refreshes.clear()
    assert isinstance(_ok(host, "cloneDeckConfigId", name="Cloned"), int)
    assert len(refreshes) == 1

    refreshes.clear()
    _ok(host, "clearUnusedTags")
    assert len(refreshes) == 1

    refreshes.clear()
    _ok(host, "replaceTags", notes=[nid_a], tag_to_replace="missing", replace_with_tag="x")
    assert len(refreshes) == 1

    # findAndReplaceInModels does not call update_dict when no text matched
    updates: list[str] = []
    orig_update = host.col.models.update_dict

    def spy_update(model, *args, **kwargs):
        updates.append(model["name"])
        return orig_update(model, *args, **kwargs)

    host.col.models.update_dict = spy_update  # type: ignore[method-assign]
    try:
        assert (
            _ok(
                host,
                "findAndReplaceInModels",
                modelName="Basic",
                findText="NO_SUCH_NEEDLE_XYZ",
                replaceText="Y",
            )
            == 0
        )
        assert updates == []
    finally:
        host.col.models.update_dict = orig_update  # type: ignore[method-assign]


class _FakeQtSignal:
    def __init__(self) -> None:
        self.callbacks: list[Any] = []

    def connect(self, cb: Any) -> None:
        self.callbacks.append(cb)

    def emit(self, *args: Any) -> None:
        for cb in list(self.callbacks):
            cb(*args)


class _FakeQtTimer:
    def __init__(self, _parent: Any) -> None:
        self.timeout = _FakeQtSignal()
        self._active = False
        self.starts: list[int] = []
        self.stops = 0

    def start(self, ms: int) -> None:
        self._active = True
        self.starts.append(ms)

    def stop(self) -> None:
        self._active = False
        self.stops += 1

    def isActive(self) -> bool:
        return self._active


class _FakeQtSocketNotifier:
    class Type:
        Read = 1

    def __init__(self, fd: int, kind: int, _parent: Any, events: list[str]) -> None:
        self.fd = fd
        self.kind = kind
        self.activated = _FakeQtSignal()
        self.enabled = True
        self.deleted = False
        self._events = events

    def setEnabled(self, value: bool) -> None:
        self.enabled = value
        self._events.append(f"notifier:enabled={value}")

    def deleteLater(self) -> None:
        self.deleted = True
        self._events.append("notifier:deleteLater")


class _FakeListenSock:
    def fileno(self) -> int:
        return 42


class _FakeAddonWebServer:
    def __init__(self, _handler: Any, events: list[str]) -> None:
        self.sock: _FakeListenSock | None = None
        self.clients: list[str] = []
        self._events = events

    def listen(self) -> None:
        self.sock = _FakeListenSock()

    def advance(self) -> None:
        self._events.append("server:advance")

    def close(self) -> None:
        self._events.append("server:close")
        self.sock = None
        self.clients = []


def _build_notifier_addon(events: list[str]) -> Any:
    class NotifierFactory(_FakeQtSocketNotifier):
        def __init__(self, fd: int, kind: int, parent: Any) -> None:
            super().__init__(fd, kind, parent, events)

    ns: dict[str, Any] = {
        "contextlib": __import__("contextlib"),
        "hmac": __import__("hmac"),
        "inspect": __import__("inspect"),
        "json": json,
        "threading": __import__("threading"),
        "time": time,
        "Card": Any,
        "Note": Any,
        "NotFoundError": Exception,
        "QMessageBox": types.SimpleNamespace(critical=lambda *a: None),
        "QSocketNotifier": NotifierFactory,
        "QTimer": _FakeQtTimer,
        "util": types.SimpleNamespace(setting=lambda k: 25 if k == "apiPollInterval" else 8765),
        "web": types.SimpleNamespace(WebServer=lambda h: _FakeAddonWebServer(h, events)),
        "format_success_reply": lambda _v, r: r,
        "format_exception_reply": lambda _v, e: str(e),
        **{
            name: type(name, (), {})
            for name in (
                "AreteActions",
                "DeckActions",
                "NoteActions",
                "CardActions",
                "ModelActions",
                "MediaActions",
                "GuiActions",
            )
        },
    }
    cls = load_addon_names("__init__.py", ["AnkiConnect"], ns)["AnkiConnect"]
    ac = cls()
    ac.window = lambda: None
    return ac


def test_ankiconnect_uses_qsocketnotifier_and_stops_timer_when_idle():
    """Verify QSocketNotifier attaches at 0 Hz idle and disables before socket close."""
    events: list[str] = []
    ac = _build_notifier_addon(events)

    ac.startWebServer()
    assert ac.acceptNotifier is not None and ac.acceptNotifier.fd == 42
    assert ac.timer is not None and ac.timer.isActive() is False  # 0 Hz idle polling

    # Incoming request with a slow client remaining -> timer starts
    ac.server.clients = ["partial-client"]
    ac.acceptNotifier.activated.emit(42)
    assert ac.timer.isActive() is True and ac.timer.starts == [25]
    assert ac.acceptNotifier.enabled is True

    # Client finishes -> timer stops again
    ac.server.clients = []
    ac.advance()
    assert ac.timer.isActive() is False

    # Shutdown disables & deletes QSocketNotifier BEFORE closing the listening socket
    events.clear()
    ac.shutdown()
    assert events.index("notifier:enabled=False") < events.index("server:close")
    assert events.index("notifier:deleteLater") < events.index("server:close")
    assert ac.acceptNotifier is None and ac.timer is None
