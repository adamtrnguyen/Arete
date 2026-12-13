import logging
import os
import sys
import threading
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any


@dataclass
class LogEntry:
    file: str
    message: str
    context: str | None = None


@dataclass
class RunRecorder:
    # Stats
    cards_generated: int = 0
    cards_synced: int = 0
    cards_failed: int = 0

    # Prune Mode Inventory (All valid NIDs/decks found in vault)
    inventory_nids: set = field(default_factory=set)
    inventory_decks: set = field(default_factory=set)
    _inventory_lock: threading.Lock = field(default_factory=threading.Lock)

    # Details
    errors: list[LogEntry] = field(default_factory=list)

    def add_inventory(self, items: Iterable[Mapping[str, Any]]):
        """Record each item's `nid` and `deck` (either may be None) for prune to keep."""
        with self._inventory_lock:
            for item in items:
                nid = item.get("nid")
                deck = item.get("deck")
                if nid:
                    self.inventory_nids.add(str(nid))
                if deck:
                    self.inventory_decks.add(str(deck))

    def add_error(self, file: Path, msg: str, context: str | None = None):
        self.errors.append(LogEntry(file.name, msg, context))


class DynamicStderrHandler(logging.StreamHandler):
    """StreamHandler that always targets the current `sys.stderr`."""

    def emit(self, record: logging.LogRecord) -> None:
        self.stream = sys.stderr
        super().emit(record)


def verbosity_to_level(verbose: int) -> int:
    """Map Arete verbosity (0=WARNING, 1=INFO, >=2=DEBUG) to a logging level."""
    if verbose <= 0:
        return logging.WARNING
    if verbose == 1:
        return logging.INFO
    return logging.DEBUG


def configure_stderr_logging(verbose: int) -> logging.Logger:
    """Ensure the `arete` logger has one stderr handler at `verbose`, preserving file handlers."""
    level = verbosity_to_level(verbose)
    arete_logger = logging.getLogger("arete")
    has_file = any(isinstance(h, logging.FileHandler) for h in arete_logger.handlers)
    # Keep logger at DEBUG when a run file handler is attached so the log file captures everything.
    arete_logger.setLevel(logging.DEBUG if has_file else level)

    stderr_handlers = [
        h
        for h in arete_logger.handlers
        if isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler)
    ]
    if not stderr_handlers:
        handler = DynamicStderrHandler(sys.stderr)
        handler.setFormatter(logging.Formatter("%(levelname)s:%(name)s:%(message)s"))
        handler.setLevel(level)
        arete_logger.addHandler(handler)
    else:
        for handler in stderr_handlers:
            if isinstance(handler, DynamicStderrHandler):
                handler.stream = sys.stderr
            handler.setLevel(level)
    return arete_logger


def setup_logging(log_dir: Path, verbose: int) -> tuple[logging.Logger, Path, str]:
    """Return (logger, log_path, run_id). Prunes old run logs first (see `rotate_logs`)."""
    log_dir.mkdir(parents=True, exist_ok=True)
    # Prune old run logs on each run so the log directory stays bounded.
    rotate_logs(log_dir)
    run_id = f"{datetime.now().strftime('%Y%m%d-%H%M%S')}_{os.getpid()}"
    main_log_path = log_dir / f"run_{run_id}.log"

    console_level = verbosity_to_level(verbose)

    # Main logger: Capture EVERYTHING at root, handlers will filter.
    logger = logging.getLogger("arete")
    logger.setLevel(logging.DEBUG)
    close_run_log(logger)

    # Console handler (Filtered by verbosity; logs go to stderr so stdout stays clean)
    sh = DynamicStderrHandler(sys.stderr)
    sh.setLevel(console_level)
    sh.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))

    # Main file handler (ALWAYS Debug to capture full trace in file)
    fh = logging.FileHandler(main_log_path, encoding="utf-8")
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))

    logger.addHandler(sh)
    logger.addHandler(fh)

    return logger, main_log_path, run_id


def close_run_log(logger: logging.Logger) -> None:
    """Detach and close every handler `setup_logging` gave `logger`.

    A run's log file stays open until this is called: Windows cannot delete, rotate or
    replace an open file, so the run that opened it closes it.
    """
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()


def rotate_logs(log_dir: Path, keep: int = 50):
    """Keep only the latest N run logs."""
    try:
        logs = sorted(log_dir.glob("run_*.log"), key=os.path.getmtime)
        for f in logs[:-keep]:
            os.remove(str(f))
    except OSError as e:
        logging.getLogger("arete").debug(f"[logs] rotation skipped: {e}")
