#!/usr/bin/env python3
"""CGI entry point: download an ebook file."""

from __future__ import annotations

import cgi
import mimetypes
import sys
import traceback
from pathlib import Path
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from exlibris.cgi.common import allowed_book_file, connect, library_books_dirs


def _fail(status: str, message: str) -> None:
    """Send a plain-text error and copy the reason to stderr for the server log."""
    print(message, file=sys.stderr)
    print(f"Status: {status}")
    print("Content-Type: text/plain; charset=utf-8")
    print()
    print(message)


def _file_unavailable(file_path: str) -> str:
    path = Path(file_path).expanduser()
    try:
        resolved = path.resolve()
    except OSError as exc:
        return f"Book file unavailable: cannot resolve {file_path}: {exc}"
    if not resolved.is_file():
        return f"Book file unavailable: missing file {resolved}"
    roots = library_books_dirs()
    listed = ", ".join(str(root) for root in roots) or "(none configured)"
    return (
        f"Book file unavailable: {resolved} is not under a configured scan path "
        f"({listed})"
    )


def main() -> None:
    try:
        _download()
    except Exception as exc:
        traceback.print_exc(file=sys.stderr)
        _fail("500 Internal Server Error", f"Download failed: {exc}")


def _download() -> None:
    form = cgi.FieldStorage()
    raw_id = form.getfirst("id")

    if not raw_id or not str(raw_id).isdigit():
        _fail("400 Bad Request", f"Bad request: missing or invalid book id ({raw_id!r})")
        return

    book_id = int(raw_id)

    try:
        with connect() as conn:
            row = conn.execute(
                "SELECT file_path, file_name, is_missing FROM books WHERE id = ?",
                (book_id,),
            ).fetchone()
    except Exception as exc:
        _fail("503 Service Unavailable", f"Database unavailable: {exc}")
        return

    if row is None:
        _fail("404 Not Found", f"Book not found: id {book_id}")
        return
    if row["is_missing"]:
        _fail(
            "404 Not Found",
            f"Book not found: id {book_id} is marked missing ({row['file_path']})",
        )
        return

    book_file = allowed_book_file(row["file_path"])
    if book_file is None:
        _fail("404 Not Found", _file_unavailable(row["file_path"]))
        return

    try:
        payload = book_file.read_bytes()
    except OSError as exc:
        _fail("500 Internal Server Error", f"Book file unreadable: {book_file}: {exc}")
        return

    mime, _ = mimetypes.guess_type(str(book_file))
    filename = quote(row["file_name"])
    print(f"Content-Type: {mime or 'application/octet-stream'}")
    print(f'Content-Disposition: attachment; filename="{filename}"')
    print(f"Content-Length: {len(payload)}")
    print()
    sys.stdout.flush()
    try:
        sys.stdout.buffer.write(payload)
    except Exception as exc:
        print(f"Download failed while sending {book_file}: {exc}", file=sys.stderr)
        traceback.print_exc(file=sys.stderr)


if __name__ == "__main__":
    main()
