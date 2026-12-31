#!/usr/bin/env python3
"""Classify the EPUBs in a directory tree with a local Ollama model."""

from __future__ import annotations

import os
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent
_VENV_PYTHON = _ROOT / ".venv" / "bin" / "python"


def _ensure_project_python() -> None:
    """Re-exec with the project venv when started via system Python."""
    if os.environ.get("EXLIBRIS_REEXEC") == "1":
        return
    try:
        import sqlalchemy  # noqa: F401
    except ModuleNotFoundError:
        if _VENV_PYTHON.is_file():
            os.environ["EXLIBRIS_REEXEC"] = "1"
            os.execv(str(_VENV_PYTHON), [str(_VENV_PYTHON), *sys.argv])
        print(
            "error: classifier dependencies are not installed.\n"
            "  python3 -m venv .venv && .venv/bin/pip install -e .",
            file=sys.stderr,
        )
        raise SystemExit(1) from None


_ensure_project_python()

import argparse

from exlibris.classify_job import open_library_connection
from exlibris.config import load_settings, resolve_database_path
from exlibris.database import DatabaseNotWritableError, get_engine, init_db
from exlibris.job_lock import LibraryJobLockedError, library_job_lock
from exlibris.ollama_classify import (
    DEFAULT_HOST,
    DEFAULT_MODEL,
    OllamaClassifyStats,
    OllamaClient,
    OllamaError,
    classify_tree,
    load_genres,
)


def _positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Ask a local Ollama model to pick up to three genres from genres.txt for "
            "each EPUB in a directory tree, and save them in the library database. "
            "Genres set by hand are kept unless -f is given."
        )
    )
    parser.add_argument("directory", type=Path, help="Directory tree to classify")
    parser.add_argument(
        "-f",
        "--force",
        action="store_true",
        help="Reclassify every book, replacing genres set by hand",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show the chosen genres without saving them",
    )
    parser.add_argument(
        "--limit",
        type=_positive_int,
        default=None,
        help="Maximum number of books to send to the model",
    )
    parser.add_argument(
        "--model", default=DEFAULT_MODEL, help="Ollama model (default: %(default)s)"
    )
    parser.add_argument(
        "--host", default=DEFAULT_HOST, help="Ollama address (default: %(default)s)"
    )
    parser.add_argument(
        "--config", "-c", type=Path, default=None, help="Path to config.json"
    )
    return parser.parse_args(argv)


def _print_stats(stats: OllamaClassifyStats, *, dry_run: bool) -> None:
    print(
        f"\n{'Dry run, nothing saved' if dry_run else 'Done'}: "
        f"{stats.found} EPUBs found, {stats.classified} classified, "
        f"{stats.kept_manual} manual genres kept, "
        f"{stats.already_done} already classified, {stats.failed} failed."
    )
    for label, count in stats.histogram.most_common():
        print(f"  {label}: {count}")
    if stats.not_indexed:
        print(
            f"{len(stats.not_indexed)} EPUBs are not in the library database "
            "(new files need ./scan_books.py; duplicates are never indexed):"
        )
        for path in stats.not_indexed[:10]:
            print(f"  {path}")
        if len(stats.not_indexed) > 10:
            print(f"  ... and {len(stats.not_indexed) - 10} more")


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    root = args.directory.expanduser()
    if not root.is_dir():
        print(f"error: not a directory: {root}", file=sys.stderr)
        return 1

    client = OllamaClient(model=args.model, host=args.host)
    try:
        genres = load_genres()
        client.check_model()
    except (OSError, ValueError, OllamaError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    settings = load_settings(args.config.expanduser() if args.config else None)
    db_path = resolve_database_path(settings.database_path)
    try:
        with library_job_lock(job_name="ollama classify"):
            engine = get_engine(db_path)
            init_db(engine)
            engine.dispose()
            conn = open_library_connection(db_path)
            try:
                stats = classify_tree(
                    conn,
                    root,
                    client=client,
                    genres=genres,
                    force=args.force,
                    dry_run=args.dry_run,
                    limit=args.limit,
                    report=lambda line: print(line, flush=True),
                )
            finally:
                conn.close()
    except (LibraryJobLockedError, DatabaseNotWritableError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    _print_stats(stats, dry_run=args.dry_run)
    if stats.stopped:
        print(f"Stopped early: {stats.stopped}", file=sys.stderr)
    return 1 if stats.failed or stats.stopped else 0


if __name__ == "__main__":
    raise SystemExit(main())
