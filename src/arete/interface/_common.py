"""Shared CLI runtime utilities: typed state, config boundary, streams, and OS launcher."""

from __future__ import annotations

import contextlib
import io
import os
import subprocess
import sys
import tomllib
from collections.abc import Callable, Generator
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import typer

from arete.application.utils.logging import configure_stderr_logging

if TYPE_CHECKING:
    from arete.application.config import AppConfig


@dataclass(frozen=True)
class CliState:
    """Global options captured once in the root CLI callback."""

    verbose: int | None = None
    config_file: Path | None = None


def make_typer(*, name: str | None = None, help: str) -> typer.Typer:
    """Build a Typer app with Arete's standard CLI defaults.

    `pretty_exceptions_show_locals=False` ensures unexpected crashes never dump
    `AppConfig` or API keys in Rich traceback frames.
    """
    return typer.Typer(
        name=name,
        help=help,
        no_args_is_help=True,
        rich_markup_mode="rich",
        pretty_exceptions_show_locals=False,
    )


def get_cli_state(ctx: typer.Context | None) -> CliState:
    """Return the `CliState` stored by the root callback, or defaults if absent."""
    cur = ctx
    while cur is not None:
        if isinstance(cur.obj, CliState):
            return cur.obj
        cur = cur.parent
    return CliState()


def configure_cli_logging(verbose_count: int) -> None:
    """Configure stderr logging for CLI invocations (1 + count: 0 -> INFO, >=1 -> DEBUG)."""
    configure_stderr_logging(1 + verbose_count)


def _format_config_error(exc: Exception) -> str:
    """Render a configuration/TOML/validation error as a concise, user-readable message."""
    from pydantic import ValidationError

    if isinstance(exc, ValidationError):
        parts = []
        for err in exc.errors():
            loc = ".".join(str(p) for p in err.get("loc", ()))
            msg = err.get("msg", "invalid value")
            parts.append(f"{loc}: {msg}" if loc else msg)
        return "Invalid configuration: " + "; ".join(parts)
    if isinstance(exc, tomllib.TOMLDecodeError):
        return f"Invalid TOML in config file: {exc}"
    return str(exc)


def __getattr__(name: str) -> Any:
    """Lazy access for `resolve_config` so `--help`/`--version` skips `pydantic_settings`."""
    if name == "resolve_config":
        from arete.application.config import resolve_config

        return resolve_config
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def resolve_cli_config(
    ctx: typer.Context | None = None,
    *,
    detect_anki: bool = False,
    on_error: Callable[[str], None] | None = None,
    **overrides: Any,
) -> AppConfig:
    """Resolve `AppConfig` from global `CliState` + command overrides with clean error handling.

    Applies resolved `config.verbose` to the stderr logger so `config.toml` and
    `ARETE_VERBOSE` take effect consistently across every command.
    """
    from pydantic import ValidationError

    resolve_fn = globals().get("resolve_config")
    if resolve_fn is None:
        from arete.application.config import resolve_config as resolve_fn

    state = get_cli_state(ctx)
    if "verbose" not in overrides and state.verbose is not None:
        overrides["verbose"] = state.verbose
    filtered = {k: v for k, v in overrides.items() if v is not None}

    kwargs: dict[str, Any] = {}
    if state.config_file is not None:
        kwargs["config_file"] = state.config_file
    if detect_anki:
        kwargs["detect_anki"] = True

    try:
        config = resolve_fn(filtered, **kwargs)
    except (ValidationError, tomllib.TOMLDecodeError, OSError) as exc:
        msg = _format_config_error(exc)
        typer.secho(f"Error: {msg}", fg="red", err=True)
        if on_error is not None:
            on_error(msg)
        raise typer.Exit(1) from exc

    if isinstance(getattr(config, "verbose", None), int):
        configure_stderr_logging(config.verbose)
    return config


def open_in_os(target: Path) -> None:
    """Open a file or directory using the platform's default handler."""
    try:
        if sys.platform == "darwin":
            proc = subprocess.run(["open", str(target)])
        elif sys.platform == "win32":
            os.startfile(str(target))  # type: ignore[attr-defined]
            return
        else:
            proc = subprocess.run(["xdg-open", str(target)])
    except FileNotFoundError as e:
        typer.secho(
            f"Error: could not open '{target}' ({e.filename} not found).",
            fg="red",
            err=True,
        )
        raise typer.Exit(1) from e
    except OSError as e:
        typer.secho(f"Error: could not open '{target}': {e}", fg="red", err=True)
        raise typer.Exit(1) from e

    if isinstance(proc.returncode, int) and proc.returncode != 0:
        typer.secho(
            f"Error: could not open '{target}' (opener exited with status {proc.returncode}).",
            fg="red",
            err=True,
        )
        raise typer.Exit(1)


@contextlib.contextmanager
def stdout_to_stderr() -> Generator[None, None, None]:
    """Send what runs inside to stderr.

    A command that prints JSON for the Obsidian plugin does its work inside this, so a
    library that prints (Anki's deprecation notices do) cannot put text before the JSON.
    """
    with contextlib.redirect_stdout(sys.stderr):
        yield


def utf8_console() -> None:
    """Print UTF-8 on stdout and stderr, whatever the console or pipe would encode.

    On Windows a pipe (how the Obsidian plugin runs `arete`) encodes with the ANSI code
    page, cp1252 on most machines, which cannot hold card text, note names or the arrow
    and check marks the CLI prints: such a print raised UnicodeEncodeError. The plugin
    decodes UTF-8. A stream already in UTF-8 is left as it is; anything still unencodable
    (a lone surrogate) is replaced, never raised.
    """
    for stream in (sys.stdout, sys.stderr):
        encoding = (getattr(stream, "encoding", None) or "").lower().replace("-", "")
        if encoding != "utf8" and isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(encoding="utf-8", errors="replace")
