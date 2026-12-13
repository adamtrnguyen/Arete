"""Z3 symbolic proofs and Hypothesis fuzzers for the bundled `arete_ankiconnect` HTTP add-on."""

from __future__ import annotations

import ipaddress
import json
from pathlib import Path
from typing import Any

import pytest
import z3 as z
from hypothesis import given, settings
from hypothesis import strategies as st

from tests.e2e.test_addon_unit import _load_util_module, _load_web_module
from tests.verification.test_proofs import prove

# ---------------------------------------------------------------------------
# Z3 symbolic proofs
# ---------------------------------------------------------------------------


def test_z3_cors_and_origin_dispatch_policy():
    """Prove disallowed origins never invoke non-permission actions or private-network preflight."""
    allow_all, has_origin, origin_valid, in_list, localhost_allowed, is_localhost = z.Bools(
        "allow_all has_origin origin_valid in_list localhost_allowed is_localhost"
    )
    is_options, req_private_net, is_req_perm = z.Bools("is_options req_private_net is_req_perm")

    allowed = z.If(
        allow_all,
        True,
        z.If(
            has_origin,
            z.And(origin_valid, z.Or(in_list, z.And(localhost_allowed, is_localhost))),
            True,
        ),
    )
    invokes_handler = z.And(z.Not(is_options), z.Or(allowed, is_req_perm))
    sets_private_net = z.And(is_options, allowed, req_private_net)

    prove(
        "disallowed origin never invokes any action other than requestPermission",
        [z.Not(allowed), z.Not(is_req_perm)],
        z.Not(invokes_handler),
    )
    prove(
        "disallowed origin never receives Access-Control-Allow-Private-Network",
        [z.Not(allowed)],
        z.Not(sets_private_net),
    )
    prove(
        "invalid UTF-8 origin is never allowed unless wildcard CORS is configured",
        [z.Not(allow_all), has_origin, z.Not(origin_valid)],
        z.Not(allowed),
    )
    prove(
        "requests without an Origin header (local CLI) are allowed",
        [z.Not(has_origin)],
        allowed,
    )


def test_z3_api_key_authentication_policy():
    """Prove `_apiKeyMatches` rejects missing/wrong/non-string keys whenever apiKey is set."""
    expected_set, provided_is_none, provided_is_str, digest_eq, is_req_perm = z.Bools(
        "expected_set provided_is_none provided_is_str digest_eq is_req_perm"
    )
    pre = [
        z.Implies(provided_is_none, z.Not(provided_is_str)),
        z.Implies(digest_eq, z.And(expected_set, provided_is_str)),
    ]
    key_matches = z.If(
        z.Not(expected_set),
        provided_is_none,
        z.And(provided_is_str, digest_eq),
    )
    authorized = z.Or(is_req_perm, key_matches)

    prove(
        "configured apiKey rejects missing (None) key on normal actions",
        pre + [expected_set, provided_is_none, z.Not(is_req_perm)],
        z.Not(authorized),
    )
    prove(
        "configured apiKey rejects non-string or wrong key on normal actions",
        pre + [expected_set, z.Not(digest_eq), z.Not(is_req_perm)],
        z.Not(authorized),
    )
    prove(
        "unset apiKey rejects unexpected client key on normal actions",
        pre + [z.Not(expected_set), z.Not(provided_is_none), z.Not(is_req_perm)],
        z.Not(authorized),
    )
    prove(
        "matching string key authorizes any action",
        pre + [expected_set, provided_is_str, digest_eq],
        authorized,
    )


def test_z3_ssrf_redirect_and_size_cap():
    """Prove bounded redirect hops, per-hop public-IP validation, and strict byte limit."""
    hops, max_redirects, streamed, chunk_len, max_bytes = z.Ints(
        "hops max_redirects streamed chunk_len max_bytes"
    )
    hop_scheme_ok, hop_all_public = z.Bools("hop_scheme_ok hop_all_public")
    hop_accepted = z.And(hop_scheme_ok, hop_all_public, hops <= max_redirects)
    pre = [
        max_redirects == 5,
        hops >= 0,
        max_bytes > 0,
        streamed >= 0,
        streamed <= max_bytes,
        chunk_len >= 0,
    ]
    write_chunk = streamed + chunk_len <= max_bytes
    streamed_next = z.If(write_chunk, streamed + chunk_len, streamed)

    prove(
        "non-http/https scheme is never fetched", pre + [z.Not(hop_scheme_ok)], z.Not(hop_accepted)
    )
    prove(
        "non-public resolved IP is never fetched",
        pre + [z.Not(hop_all_public)],
        z.Not(hop_accepted),
    )
    prove(
        "exceeding _MAX_REDIRECTS never fetches", pre + [hops > max_redirects], z.Not(hop_accepted)
    )
    prove("buffered media bytes never exceed MAX_MEDIA_BYTES", pre, streamed_next <= max_bytes)


def test_z3_http_framing_request_smuggling_safety():
    """Prove HTTP framing rejects oversized, negative, duplicate CL, or TE headers."""
    has_sep, has_te, dup_cl = z.Bools("has_sep has_te dup_cl")
    hdr_len, cl, data_len, max_hdr, max_req = z.Ints("hdr_len cl data_len max_hdr max_req")
    pre = [
        max_hdr == 65536,
        max_req == 67108864,
        hdr_len >= 0,
        data_len >= 0,
        z.Implies(has_sep, data_len >= hdr_len + 4),
    ]
    total_len = hdr_len + 4 + cl
    rejected = z.Or(
        z.And(z.Not(has_sep), data_len > max_hdr),
        z.And(
            has_sep,
            z.Or(hdr_len > max_hdr, has_te, dup_cl, cl < 0, total_len > max_req),
        ),
    )
    dispatched = z.And(has_sep, z.Not(rejected), data_len >= total_len)

    prove("Transfer-Encoding is never dispatched", pre + [has_sep, has_te], z.Not(dispatched))
    prove(
        "duplicate Content-Length is never dispatched", pre + [has_sep, dup_cl], z.Not(dispatched)
    )
    prove("negative Content-Length is never dispatched", pre + [has_sep, cl < 0], z.Not(dispatched))
    prove("oversized request is never dispatched", pre + [total_len > max_req], z.Not(dispatched))
    prove("truncated body is never dispatched", pre + [data_len < total_len], z.Not(dispatched))


# ---------------------------------------------------------------------------
# Hypothesis fuzzing on real `arete_ankiconnect/web.py` and `util.py`
# ---------------------------------------------------------------------------


@settings(max_examples=100, deadline=None)
@given(
    method=st.sampled_from([b"POST", b"GET", b"OPTIONS"]),
    body=st.binary(max_size=256),
    cut=st.integers(min_value=0, max_value=300),
)
def test_hypothesis_http_parse_request_framing(method, body, cut):
    web_mod = _load_web_module()
    client = web_mod.WebClient(None, lambda req: b"")
    raw = (
        method
        + b" / HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: "
        + str(len(body)).encode()
        + b"\r\n\r\n"
        + body
    )
    # Any strict prefix returns (None, 0) without dispatching a partial body.
    if cut < len(raw):
        req, consumed = client.parseRequest(bytearray(raw[:cut]))
        assert req is None and consumed == 0

    req, consumed = client.parseRequest(bytearray(raw))
    assert req is not None
    assert consumed == len(raw)
    assert req.method == method
    assert req.body == body


@settings(max_examples=60, deadline=None)
@given(
    cl1=st.integers(min_value=0, max_value=100),
    cl2=st.integers(min_value=0, max_value=100),
)
def test_hypothesis_http_rejects_request_smuggling_headers(cl1, cl2):
    web_mod = _load_web_module()
    client = web_mod.WebClient(None, lambda req: b"")

    dup_req = bytearray(
        f"POST / HTTP/1.1\r\nContent-Length: {cl1}\r\nContent-Length: {cl2}\r\n\r\n".encode()
    )
    with pytest.raises(web_mod._HttpParseError) as exc_dup:
        client.parseRequest(dup_req)
    assert exc_dup.value.status == "400 Bad Request"

    te_req = bytearray(b"POST / HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n")
    with pytest.raises(web_mod._HttpParseError) as exc_te:
        client.parseRequest(te_req)
    assert exc_te.value.status == "501 Not Implemented"


@settings(max_examples=100, deadline=None)
@given(
    origin=st.one_of(
        st.text(max_size=60),
        st.sampled_from(
            [
                "http://localhost",
                "https://localhost:8765",
                "http://127.0.0.1:1",
                "http://[::1]:8765",
                "https://[::1]",
                "http://localhost:0",
                "http://localhost:65536",
                "http://localhost.evil.com",
                "https://evil.test\r\nX-Injected: 1",
                "http://127.0.0.1:abc",
            ]
        ),
    )
)
def test_hypothesis_cors_header_sanitization_and_origin_enforcement(origin):
    web_mod = _load_web_module({"webCorsOriginList": ["http://localhost"]})
    sanitized = web_mod._sanitize_header_value(origin)
    assert "\r" not in sanitized and "\n" not in sanitized

    invoked: list[dict[str, Any]] = []
    server = web_mod.WebServer(
        lambda params: invoked.append(params) or {"result": "ok", "error": None}
    )
    req = web_mod.WebRequest(
        method=b"POST",
        headers={b"origin": origin.encode("utf-8")},
        body=json.dumps({"action": "deckNames", "version": 6}).encode("utf-8"),
    )
    allowed, cors = server.allowOrigin(req)
    resp = server.handlerWrapper(req)
    header_part = resp.split(b"\r\n\r\n", 1)[0]
    assert b"X-Injected" not in header_part
    assert allowed == web_mod._is_localhost_origin(origin)
    if not allowed:
        assert invoked == []
        assert resp.startswith(b"HTTP/1.1 403 Forbidden\r\n")
        assert cors == "http://localhost"
    else:
        assert len(invoked) == 1
        assert resp.startswith(b"HTTP/1.1 200 OK\r\n")


@settings(max_examples=120, deadline=None)
@given(
    payload=st.recursive(
        st.one_of(st.none(), st.booleans(), st.integers(), st.text(max_size=12)),
        lambda children: st.one_of(
            st.lists(children, max_size=3),
            st.dictionaries(
                st.sampled_from(["action", "version", "params", "key", "extra"]),
                children,
                max_size=4,
            ),
        ),
        max_leaves=8,
    )
)
def test_hypothesis_validate_request_schema(payload):
    web_mod = _load_web_module()
    expected_ok = (
        isinstance(payload, dict)
        and isinstance(payload.get("action"), str)
        and len(payload["action"]) >= 1
        and ("version" not in payload or type(payload["version"]) is int)
        and ("params" not in payload or isinstance(payload["params"], dict))
    )
    if expected_ok:
        web_mod._validate_request(payload)
    else:
        with pytest.raises(ValueError):
            web_mod._validate_request(payload)


@settings(max_examples=120, deadline=None)
@given(
    ip_obj=st.one_of(
        st.ip_addresses(v=4),
        st.ip_addresses(v=6),
        st.sampled_from(
            [
                ipaddress.ip_address("127.0.0.1"),
                ipaddress.ip_address("10.0.0.1"),
                ipaddress.ip_address("169.254.169.254"),
                ipaddress.ip_address("192.168.1.1"),
                ipaddress.ip_address("100.64.0.1"),
                ipaddress.ip_address("::1"),
                ipaddress.ip_address("::ffff:127.0.0.1"),
                ipaddress.ip_address("::ffff:10.0.0.1"),
                ipaddress.ip_address("fe80::1"),
                ipaddress.ip_address("fc00::1"),
                ipaddress.ip_address("93.184.216.34"),
            ]
        ),
    ),
    scheme=st.sampled_from(["http", "https", "file", "ftp", "gopher", "javascript"]),
)
def test_hypothesis_ssrf_ip_and_url_validation(tmp_path_factory, ip_obj, scheme):
    addon_dir = tmp_path_factory.mktemp("addon_util")
    (addon_dir / "config.json").write_text("{}", encoding="utf-8")
    util_mod, _ = _load_util_module(addon_dir, lambda _n: {})

    check_ip = getattr(ip_obj, "ipv4_mapped", None) or ip_obj
    expected_public = bool(
        check_ip.is_global
        and not (
            check_ip.is_private
            or check_ip.is_loopback
            or check_ip.is_link_local
            or check_ip.is_multicast
            or check_ip.is_reserved
            or check_ip.is_unspecified
        )
    )
    assert util_mod._isPublicIp(str(ip_obj)) is expected_public

    host = f"[{ip_obj}]" if ip_obj.version == 6 else str(ip_obj)
    url = f"{scheme}://{host}/pic.png"
    if scheme in {"http", "https"} and expected_public:
        assert util_mod.validateDownloadUrl(url) == url
    else:
        with pytest.raises(Exception):  # noqa: B017 - add-on raises base Exception by convention
            util_mod.validateDownloadUrl(url)


@settings(max_examples=80, deadline=None)
@given(
    parts=st.lists(
        st.sampled_from(["safe", "..", "sub", "deck.apkg", "deck.colpkg", "deck.txt", "a\x00b"]),
        min_size=1,
        max_size=4,
    )
)
def test_hypothesis_validate_package_path_blocks_traversal_null_and_bad_ext(
    tmp_path_factory, parts
):
    base = tmp_path_factory.mktemp("pkg_path")
    (base / "config.json").write_text("{}", encoding="utf-8")
    util_mod, _ = _load_util_module(base, lambda _n: {})

    candidate = "/".join(parts)
    has_bad = (
        "\x00" in candidate
        or ".." in Path(candidate).parts
        or Path(candidate).suffix.lower() not in {".apkg", ".colpkg"}
    )
    if has_bad:
        with pytest.raises(Exception):  # noqa: B017 - add-on raises base Exception by convention
            util_mod.validatePackagePath(str(base / candidate), allow_existing=False)
