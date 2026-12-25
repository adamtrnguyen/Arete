"""Write one version into every file that carries one.

Arete ships three artifacts from one repository. `pyproject.toml` is the single
source of truth for the version, and `obsidian-plugin/manifest.json` (plus
`obsidian-plugin/versions.json`) is the single source of truth for the plugin
metadata mirrored at the repository root for Obsidian Community Plugins and BRAT.

    uv run --no-sync python scripts/sync_versions.py          # write
    uv run --no-sync python scripts/sync_versions.py --check  # fail on drift
"""

from __future__ import annotations

import json
import re
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PLUGIN_MANIFEST = ROOT / "obsidian-plugin" / "manifest.json"
ROOT_MANIFEST = ROOT / "manifest.json"
PLUGIN_VERSIONS = ROOT / "obsidian-plugin" / "versions.json"
ROOT_VERSIONS = ROOT / "versions.json"
ADDON_MANIFEST = ROOT / "arete_ankiconnect" / "manifest.json"
ADDON_INIT = ROOT / "arete_ankiconnect" / "__init__.py"
DOCKERFILE = ROOT / "docker" / "Dockerfile"

# Files whose version is a JSON "version" key.
JSON_TARGETS = [
    PLUGIN_MANIFEST,  # what BRAT and Obsidian install
    ROOT / "obsidian-plugin" / "package.json",
    ADDON_MANIFEST,  # the Anki add-on
]


def _pyproject() -> dict:
    return tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))


def source_version() -> str:
    version = _pyproject().get("project", {}).get("version")
    if not isinstance(version, str) or not version:
        raise SystemExit("pyproject.toml has no version")
    return version


def source_anki_version() -> str:
    deps = _pyproject().get("project", {}).get("dependencies", [])
    for dep in deps:
        match = re.fullmatch(r"anki==(\d+\.\d+\.\d+)", dep.strip())
        if match:
            return match.group(1)
    raise SystemExit("pyproject.toml has no exact anki==X.Y.Z pin")


def _rewrite_json_key(text: str, key: str, value: str, path: Path) -> str:
    updated = re.sub(rf'("{re.escape(key)}"\s*:\s*)"[^"]*"', rf'\g<1>"{value}"', text, count=1)
    if json.loads(updated).get(key) != value:
        raise SystemExit(f"{path}: could not rewrite {key!r} safely")
    return updated


def _rewrite_version(text: str, version: str, path: Path) -> str:
    return _rewrite_json_key(text, "version", version, path)


def sync_json(path: Path, version: str, check: bool) -> str | None:
    """Return a description of the change, or None when already correct."""
    if not path.exists():
        return None
    text = path.read_text(encoding="utf-8")
    data = json.loads(text)
    keys = ["version"]
    if "human_version" in data:
        keys.append("human_version")
    drifted = [k for k in keys if data.get(k) != version]
    if not drifted:
        return None
    if not check:
        updated = text
        for key in drifted:
            updated = _rewrite_json_key(updated, key, version, path)
        path.write_text(updated, encoding="utf-8")
    return f"{path.relative_to(ROOT)}: {', '.join(drifted)} -> {version}"


def _check_dockerfile_anki_pins(anki_ver: str) -> list[str]:
    """Verify `anki` and `aqt` pins in `docker/Dockerfile` match `anki_ver`."""
    if not DOCKERFILE.exists():
        return []
    docker_text = DOCKERFILE.read_text(encoding="utf-8")
    mismatches: list[str] = []
    for pkg in ("anki", r"aqt(?:\[qt6\])?"):
        match = re.search(rf"{pkg}==(\d+\.\d+\.\d+)", docker_text)
        if not match or match.group(1) != anki_ver:
            found = match.group(1) if match else "missing"
            mismatches.append(f"docker/Dockerfile ({pkg}): {found} != {anki_ver}")
    return mismatches


def _check_addon_anki_pins(parts: tuple[int, ...], point_version: int) -> list[str]:
    """Verify `arete_ankiconnect/__init__.py` and `manifest.json` match the pinned Anki version."""
    mismatches: list[str] = []
    if ADDON_INIT.exists():
        init_text = ADDON_INIT.read_text(encoding="utf-8")
        match = re.search(r"anki_version\s*<\s*\((\d+),\s*(\d+),\s*(\d+)\)", init_text)
        found_tuple = tuple(int(g) for g in match.groups()) if match else None
        if found_tuple != parts:
            mismatches.append(f"arete_ankiconnect/__init__.py: {found_tuple} != {parts}")

    if ADDON_MANIFEST.exists():
        manifest = json.loads(ADDON_MANIFEST.read_text(encoding="utf-8"))
        if manifest.get("min_point_version") != point_version:
            mismatches.append(
                f"arete_ankiconnect/manifest.json min_point_version: "
                f"{manifest.get('min_point_version')} != {point_version}"
            )
    return mismatches


def check_anki_pin_parity(anki_ver: str) -> list[str]:
    """Verify Dockerfile and arete_ankiconnect match pyproject.toml's pinned Anki version."""
    parts = tuple(int(p) for p in anki_ver.split("."))
    point_version = parts[0] * 10000 + parts[1] * 100 + parts[2]
    return _check_dockerfile_anki_pins(anki_ver) + _check_addon_anki_pins(parts, point_version)


def sync_root_manifest(version: str, check: bool) -> str | None:
    """Keep the repository-root manifest.json identical to obsidian-plugin/manifest.json."""
    plugin_text = PLUGIN_MANIFEST.read_text(encoding="utf-8")
    expected_text = (
        plugin_text
        if json.loads(plugin_text).get("version") == version
        else _rewrite_version(plugin_text, version, PLUGIN_MANIFEST)
    )
    if ROOT_MANIFEST.exists():
        root_text = ROOT_MANIFEST.read_text(encoding="utf-8")
        if json.loads(root_text) == json.loads(expected_text):
            return None
    if not check:
        ROOT_MANIFEST.write_text(expected_text, encoding="utf-8")
    return "manifest.json: sync with obsidian-plugin/manifest.json"


def _expected_versions_data(version: str) -> tuple[dict[str, str], str]:
    manifest = json.loads(PLUGIN_MANIFEST.read_text(encoding="utf-8"))
    min_app = manifest.get("minAppVersion", "0.15.0")
    data = (
        json.loads(PLUGIN_VERSIONS.read_text(encoding="utf-8")) if PLUGIN_VERSIONS.exists() else {}
    )
    if data.get(version) == min_app:
        return data, min_app
    return {version: min_app, **data}, min_app


def sync_versions_json(version: str, check: bool) -> str | None:
    """The plugin's version -> minAppVersion map needs an entry for each release."""
    expected, min_app = _expected_versions_data(version)
    current = (
        json.loads(PLUGIN_VERSIONS.read_text(encoding="utf-8")) if PLUGIN_VERSIONS.exists() else {}
    )
    if current == expected:
        return None
    if not check:
        PLUGIN_VERSIONS.write_text(json.dumps(expected, indent="\t") + "\n", encoding="utf-8")
    return f"obsidian-plugin/versions.json: add {version} -> {min_app}"


def sync_root_versions(version: str, check: bool) -> str | None:
    """Keep the repository-root versions.json identical to obsidian-plugin/versions.json."""
    expected, _min_app = _expected_versions_data(version)
    if ROOT_VERSIONS.exists():
        root_data = json.loads(ROOT_VERSIONS.read_text(encoding="utf-8"))
        if root_data == expected:
            return None
    if not check:
        ROOT_VERSIONS.write_text(json.dumps(expected, indent="\t") + "\n", encoding="utf-8")
    return "versions.json: sync with obsidian-plugin/versions.json"


def main() -> int:
    check = "--check" in sys.argv
    version = source_version()
    anki_ver = source_anki_version()
    changes = [c for c in (sync_json(p, version, check) for p in JSON_TARGETS) if c]
    for extra in (
        sync_root_manifest(version, check),
        sync_versions_json(version, check),
        sync_root_versions(version, check),
    ):
        if extra:
            changes.append(extra)

    anki_mismatches = check_anki_pin_parity(anki_ver)

    if not changes and not anki_mismatches:
        print(f"every version is {version} (anki {anki_ver})")
        return 0
    for change in changes:
        print(("would update " if check else "updated ") + change)
    for mismatch in anki_mismatches:
        print(f"anki pin mismatch: {mismatch}", file=sys.stderr)
    if check or anki_mismatches:
        if changes and check:
            print(
                "\nversions disagree. Run: uv run --no-sync python scripts/sync_versions.py",
                file=sys.stderr,
            )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
