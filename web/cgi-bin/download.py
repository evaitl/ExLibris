#!/usr/bin/env python3
"""CGI entry point: download an ebook file."""

from __future__ import annotations

import cgi
import mimetypes
import sqlite3
import sys
import traceback
from pathlib import Path
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


from exlibris.cgi.common import (
    allowed_book_file,
    connect,
    get_current_user,
    may_access_book,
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

            current_user = get_current_user(conn)
            try:
                row = conn.execute(
                    "SELECT file_path, file_name, is_missing, genre FROM books WHERE id = ?",
                    (book_id,),
                ).fetchone()
            except sqlite3.OperationalError:
                row = conn.execute(
                    "SELECT file_path, file_name, is_missing FROM books WHERE id = ?",
                    (book_id,),
                ).fetchone()
    except FileNotFoundError:
        print("Status: 503 Service Unavailable")
        print("Content-Type: text/plain; charset=utf-8")
        print()
        print("Database unavailable")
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

    genre = row["genre"] if "genre" in row.keys() else None
    if not may_access_book(user=current_user, genre=genre):
        print("Status: 404 Not Found")
        print("Content-Type: text/plain; charset=utf-8")
        print()
        print("Book not found")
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
