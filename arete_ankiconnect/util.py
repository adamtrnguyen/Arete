# Copyright 2016-2021 Alex Yatskov
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program. If not, see <http://www.gnu.org/licenses/>.

import copy
import enum
import io
import ipaddress
import os
import socket
import urllib.parse
from pathlib import Path

import anki
import anki.sync
import aqt

#
# Utilities
#

MAX_MEDIA_BYTES = 64 * 1024 * 1024  # 64 MiB cap on media downloads and local file reads
_MAX_REDIRECTS = 5
_REDIRECT_CODES = frozenset({301, 302, 303, 307, 308})
_PACKAGE_EXTENSIONS = frozenset({".apkg", ".colpkg"})


class MediaType(enum.Enum):
    Audio = 1
    Video = 2
    Picture = 3


def _isPublicIp(addr):
    ip = ipaddress.ip_address(addr)
    if getattr(ip, "ipv4_mapped", None) is not None:
        ip = ip.ipv4_mapped
    return ip.is_global and not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def _resolveHostAddrs(hostname, parsed):
    """Return resolved IP strings for `hostname` (literal IP or DNS lookup)."""
    try:
        ipaddress.ip_address(hostname)
        return {hostname}
    except ValueError:
        port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
        try:
            infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
        except OSError as e:
            raise Exception(f"failed to resolve media host {hostname!r}: {e}") from e
        addrs = {info[4][0] for info in infos if info[4]}
        if not addrs:
            raise Exception(f"failed to resolve media host {hostname!r}") from None
        return addrs


def validateDownloadUrl(url):
    """Allow only public http/https URLs; reject loopback, private, and local schemes."""
    if not isinstance(url, str) or not url.strip():
        raise Exception("invalid media URL")
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme.lower() not in {"http", "https"}:
        raise Exception(f"unsupported URL scheme: {parsed.scheme!r}")
    hostname = parsed.hostname
    if not hostname:
        raise Exception("media URL is missing a host")

    for addr in _resolveHostAddrs(hostname, parsed):
        if not _isPublicIp(addr):
            raise Exception(f"refusing to download media from non-public address: {hostname}")
    return url


def _fetchNoRedirect(client, url):
    if hasattr(client, "session") and client.session is not None:
        headers = {}
        if hasattr(client, "_agent_name"):
            headers["User-Agent"] = client._agent_name()
        return client.session.get(
            url,
            stream=True,
            headers=headers,
            timeout=client.timeout,
            verify=getattr(client, "verify", True),
            allow_redirects=False,
        )
    return client.get(url)


def _readLimitedResponse(client, resp, max_bytes):
    headers = getattr(resp, "headers", None) or {}
    content_length = headers.get("Content-Length") or headers.get("content-length")
    if content_length is not None:
        try:
            if int(content_length) > max_bytes:
                raise Exception(f"media download exceeds {max_bytes} byte limit")
        except ValueError:
            pass

    if hasattr(resp, "iter_content"):
        buf = io.BytesIO()
        total = 0
        for chunk in resp.iter_content(chunk_size=65536):
            total += len(chunk)
            if total > max_bytes:
                raise Exception(f"media download exceeds {max_bytes} byte limit")
            buf.write(chunk)
        return buf.getvalue()

    data = client.stream_content(resp)
    if len(data) > max_bytes:
        raise Exception(f"media download exceeds {max_bytes} byte limit")
    return data


def download(url):
    current = validateDownloadUrl(url)
    with anki.sync.AnkiRequestsClient() as client:
        client.timeout = setting("webTimeout") / 1000
        for _ in range(_MAX_REDIRECTS + 1):
            resp = _fetchNoRedirect(client, current)
            if resp.status_code in _REDIRECT_CODES:
                headers = getattr(resp, "headers", None) or {}
                location = headers.get("Location") or headers.get("location")
                if hasattr(resp, "close"):
                    resp.close()
                if not location:
                    raise Exception(f"{current} redirect missing Location header")
                current = validateDownloadUrl(urllib.parse.urljoin(current, location))
                continue
            if resp.status_code != 200:
                raise Exception(f"{current} download failed with return code {resp.status_code}")
            return _readLimitedResponse(client, resp, MAX_MEDIA_BYTES)
        raise Exception(f"{url} exceeded maximum redirects ({_MAX_REDIRECTS})")


def requirePackageFileAccess():
    """Gate package export/import unless apiKey or explicit allowPackageFileAccess is enabled."""
    if not (setting("apiKey") or setting("allowPackageFileAccess")):
        raise Exception(
            "package file access is disabled; configure apiKey or set "
            "allowPackageFileAccess to true"
        )


def validatePackagePath(path, *, allow_existing):
    """Validate an .apkg/.colpkg path, blocking traversal, symlinks, and overwrites."""
    if not isinstance(path, str) or not path or "\0" in path:
        raise Exception("invalid package path")
    raw = Path(path)
    if ".." in raw.parts:
        raise Exception("package path must not contain path traversal segments")
    if raw.suffix.lower() not in _PACKAGE_EXTENSIONS:
        raise Exception("package path must end with .apkg or .colpkg")
    if raw.is_symlink():
        raise Exception("package path must not be a symlink")
    resolved = raw.resolve()
    if allow_existing:
        if not resolved.is_file():
            raise Exception(f"package file not found: {path}")
    else:
        if raw.exists() or resolved.exists():
            raise Exception(f"refusing to overwrite existing file: {path}")
        if not resolved.parent.is_dir():
            raise Exception(f"export directory does not exist: {raw.parent}")
    return str(resolved)


def api():
    def decorator(func):
        func.api = True
        return func

    return decorator


DEFAULT_CONFIG = {
    "apiKey": None,
    "apiLogPath": None,
    "apiPollInterval": 25,
    "apiVersion": 6,
    "allowPackageFileAccess": False,
    # Higher backlog helps absorb bursty parallel clients during sync.
    "webBacklog": 128,
    "webBindAddress": "127.0.0.1",
    "webBindPort": 8765,
    "webCorsOriginList": ["http://localhost"],
    "ignoreOriginList": [],
    "webTimeout": 10000,
    "vault_root": "",
}


_UNSET = object()


def _env_setting(key):
    if key == "webBindAddress":
        env_val = os.getenv("ANKICONNECT_BIND_ADDRESS")
        if env_val:
            return env_val
    elif key == "webBindPort":
        env_val = os.getenv("ANKICONNECT_BIND_PORT")
        if env_val:
            try:
                return int(env_val)
            except ValueError as e:
                raise ValueError(f"invalid ANKICONNECT_BIND_PORT: {env_val!r}") from e
    elif key == "apiKey":
        env_val = os.getenv("ANKICONNECT_API_KEY")
        if env_val:
            return env_val
    return _UNSET


def setting(key):
    # Support environment variable overrides for critical settings in Docker/CI
    override = _env_setting(key)
    if override is not _UNSET:
        return override

    cfg = config()
    if key in cfg:
        value = cfg[key]
    elif key in DEFAULT_CONFIG:
        value = DEFAULT_CONFIG[key]
    else:
        raise Exception(f"setting {key} not found")

    # Treat empty string apiKey identically to null/unset so blank config entries don't lock out.
    if key == "apiKey" and value == "":
        return None
    # A caller may mutate what it gets (CORS list, permission prompts); keep the cache intact.
    if isinstance(value, list | dict | set):
        return copy.deepcopy(value)
    return value


_configFiles = None
_configCache = None


def _fileStamp(path):
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size, st.st_ino)


def config():
    """The add-on config as a dict (`addonManager.getConfig`, or `{}` when missing/corrupt).

    getConfig opens and parses config.json and meta.json on every call. They are re-read
    here only when either file's stamp changes, so an edit in Anki's config dialog (which
    writes meta.json) or by hand still applies to the next request.
    """
    global _configFiles, _configCache
    manager = aqt.mw.addonManager
    if _configFiles is None:
        folder = manager.addonsFolder(manager.addonFromModule(__name__))
        _configFiles = (os.path.join(folder, "config.json"), os.path.join(folder, "meta.json"))
    stamp = tuple(_fileStamp(path) for path in _configFiles)
    if _configCache is None or _configCache[0] != stamp:
        loaded = manager.getConfig(__name__)
        _configCache = (stamp, loaded if isinstance(loaded, dict) else {})
    return _configCache[1]
