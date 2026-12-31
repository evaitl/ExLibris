"""Tests for the Ollama genre classifier, using a fake local Ollama server."""

from __future__ import annotations

import importlib.util
import json
import sqlite3
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from exlibris.genres import ALLOWED_GENRE_LABELS
from exlibris.ollama_classify import (
    DEFAULT_MODEL,
    GENRE_SOURCE,
    OllamaClient,
    OllamaContextError,
    OllamaError,
    OllamaUnavailableError,
    build_messages,
    classify_tree,
    estimate_tokens,
    fit_messages,
    load_genres,
    parse_reply,
    prompt_tokens,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
GENRES = load_genres()


class FakeOllama:
    """Serves /api/tags and /api/chat; ``replies`` is consumed, then repeats."""

    def __init__(self) -> None:
        self.models = [DEFAULT_MODEL]
        self.replies: list[str | int] = ['{"genres": ["Fantasy"]}']
        self.requests: list[dict] = []
        self.on_chat = lambda: None
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def _send(self, status: int, body: dict) -> None:
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:
                self._send(200, {"models": [{"name": name} for name in fake.models]})

            def do_POST(self) -> None:
                length = int(self.headers["Content-Length"])
                fake.requests.append(json.loads(self.rfile.read(length)))
                fake.on_chat()
                reply = fake.replies.pop(0) if len(fake.replies) > 1 else fake.replies[0]
                if isinstance(reply, tuple):
                    self._send(reply[0], {"error": reply[1]})
                elif isinstance(reply, int):
                    self._send(reply, {"error": "boom"})
                else:
                    self._send(200, {"message": {"role": "assistant", "content": reply}})

            def log_message(self, *_args) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.host = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def ollama():
    fake = FakeOllama()
    yield fake
    fake.close()


@pytest.fixture
def conn(tmp_path: Path):
    connection = sqlite3.connect(tmp_path / "library.db")
    connection.row_factory = sqlite3.Row
    connection.execute(
        """
        CREATE TABLE books (
            id INTEGER PRIMARY KEY, file_path TEXT UNIQUE, title TEXT, authors TEXT,
            description TEXT, content_hash TEXT, genre TEXT, genre_source TEXT,
            classified_content_hash TEXT
        )
        """
    )
    yield connection
    connection.close()


def _write_epub(path: Path, body: str = "The wizard met a dragon.") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "META-INF/container.xml",
            '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<rootfiles><rootfile full-path="content.opf"/></rootfiles></container>',
        )
        archive.writestr(
            "content.opf",
            '<package xmlns="http://www.idpf.org/2007/opf"><manifest>'
            '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
            '</manifest><spine><itemref idref="c1"/></spine></package>',
        )
        archive.writestr("c1.xhtml", f"<html><body><p>{body}</p></body></html>")
    return path.resolve()


def _add_book(
    conn: sqlite3.Connection,
    path: Path,
    *,
    genre: str | None = None,
    source: str | None = None,
) -> int:
    _write_epub(path)
    cursor = conn.execute(
        "INSERT INTO books (file_path, title, authors, content_hash, genre, genre_source)"
        " VALUES (?, ?, 'Ann Author', 'hash', ?, ?)",
        (str(path.resolve()), path.stem, genre, source),
    )
    conn.commit()
    return int(cursor.lastrowid)


def _genre(conn: sqlite3.Connection, book_id: int) -> tuple:
    return tuple(
        conn.execute(
            "SELECT genre, genre_source FROM books WHERE id = ?", (book_id,)
        ).fetchone()
    )


def _run(conn, root: Path, ollama: FakeOllama, **kwargs):
    return classify_tree(
        conn,
        root,
        client=OllamaClient(host=ollama.host),
        genres=GENRES,
        report=lambda _line: None,
        **kwargs,
    )


def test_genres_file_matches_library_vocabulary() -> None:
    assert set(GENRES) == ALLOWED_GENRE_LABELS


def test_load_genres_rejects_unknown_label(tmp_path: Path) -> None:
    path = tmp_path / "genres.txt"
    path.write_text("Fantasy\nSteampunk\n")
    with pytest.raises(ValueError, match="Steampunk"):
        load_genres(path)


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ('{"genres": ["Fantasy"]}', ["Fantasy"]),
        ('{"genres": ["Romance", "Fantasy"]}', ["Romance", "Fantasy"]),
        ('{"genres": ["Fantasy", "fantasy"]}', ["Fantasy"]),
        (
            '{"genres": ["Fantasy", "Romance", "Horror", "Drama"]}',
            ["Fantasy", "Romance", "Horror"],
        ),
        ('```json\n{"genres": ["science fiction"]}\n```', ["Science Fiction"]),
        ("**Mystery**, **Crime**.", ["Mystery", "Crime"]),
        ("Children's", ["Children's"]),
        ('{"genres": ["Fantasy", "Steampunk"]}', []),
        ('{"genres": []}', []),
        ('{"genres": [1]}', []),
        ("{broken}", []),
        ("It could be Fantasy or Horror", []),
        ("", []),
    ],
)
def test_parse_reply(reply: str, expected: list[str]) -> None:
    assert parse_reply(reply, GENRES) == expected


def test_parse_reply_respects_a_shortened_genre_list() -> None:
    assert parse_reply('{"genres": ["Horror"]}', ["Fantasy"]) == []


def test_multiple_genres_are_saved_in_order_and_counted(
    tmp_path: Path, conn, ollama
) -> None:
    book = _add_book(conn, tmp_path / "books/a.epub")
    ollama.replies = ['{"genres": ["Romance", "Fantasy", "Adventure"]}']
    stats = _run(conn, tmp_path / "books", ollama)
    assert _genre(conn, book) == ("Romance, Fantasy, Adventure", GENRE_SOURCE)
    assert stats.classified == 1
    assert stats.histogram == {"Romance": 1, "Fantasy": 1, "Adventure": 1}


def test_books_from_the_single_genre_version_are_redone(
    tmp_path: Path, conn, ollama
) -> None:
    book = _add_book(conn, tmp_path / "books/a.epub", genre="Drama", source="ollama")
    conn.execute("UPDATE books SET classified_content_hash = content_hash")
    conn.commit()
    assert _run(conn, tmp_path / "books", ollama).classified == 1
    assert _genre(conn, book) == ("Fantasy", GENRE_SOURCE)
    assert _run(conn, tmp_path / "books", ollama).already_done == 1


def test_default_replaces_automatic_and_empty_but_keeps_manual(
    tmp_path: Path, conn, ollama
) -> None:
    root = tmp_path / "books"
    empty = _add_book(conn, root / "a.epub")
    auto = _add_book(conn, root / "deep/er/b.epub", genre="Horror", source="auto")
    manual = _add_book(conn, root / "c.epub", genre="Poetry", source="manual")

    stats = _run(conn, root, ollama)

    assert _genre(conn, empty) == ("Fantasy", GENRE_SOURCE)
    assert _genre(conn, auto) == ("Fantasy", GENRE_SOURCE)
    assert _genre(conn, manual) == ("Poetry", "manual")
    assert (stats.classified, stats.kept_manual, stats.failed) == (2, 1, 0)


def test_force_replaces_manual_and_already_classified(
    tmp_path: Path, conn, ollama
) -> None:
    root = tmp_path / "books"
    manual = _add_book(conn, root / "a.epub", genre="Poetry", source="manual")
    _run(conn, root, ollama, force=True)
    assert _genre(conn, manual) == ("Fantasy", GENRE_SOURCE)
    assert _run(conn, root, ollama, force=True).classified == 1


def test_rerun_skips_finished_books_until_content_changes(
    tmp_path: Path, conn, ollama
) -> None:
    root = tmp_path / "books"
    for name in ("a", "b", "c"):
        _add_book(conn, root / f"{name}.epub")

    assert _run(conn, root, ollama, limit=2).classified == 2
    second = _run(conn, root, ollama, limit=2)
    assert (second.classified, second.already_done) == (1, 2)

    conn.execute("UPDATE books SET content_hash = 'new' WHERE title = 'a'")
    third = _run(conn, root, ollama)
    assert (third.classified, third.already_done) == (1, 2)


def test_dry_run_saves_nothing(tmp_path: Path, conn, ollama) -> None:
    book = _add_book(conn, tmp_path / "books/a.epub")
    assert _run(conn, tmp_path / "books", ollama, dry_run=True).classified == 1
    assert _genre(conn, book) == (None, None)


def test_only_indexed_epubs_inside_the_tree(tmp_path: Path, conn, ollama) -> None:
    inside = _add_book(conn, tmp_path / "books/a.epub")
    outside = _add_book(conn, tmp_path / "books2/b.epub")
    stray = _write_epub(tmp_path / "books/stray.epub")

    stats = _run(conn, tmp_path / "books", ollama)

    assert _genre(conn, inside)[0] == "Fantasy"
    assert _genre(conn, outside) == (None, None)
    assert stats.not_indexed == [str(stray)]


CONTEXT_ERROR = (
    400,
    "the prompt is longer than the context length currently available to the model",
)


def test_dense_excerpt_is_shortened_to_fit_the_context() -> None:
    messages = build_messages(
        GENRES,
        title="Dental Floss",
        authors="Author",
        description="A book.",
        sample="字" * 12_000,
    )
    assert prompt_tokens(messages) > 8192
    fitted = fit_messages(messages, 8192)
    assert prompt_tokens(fitted) <= 8192 - 256
    assert "Dental Floss" in fitted[1]["content"]
    assert estimate_tokens("abcd") == 2


def test_context_overflow_is_retried_with_a_smaller_window(
    tmp_path: Path, conn, ollama
) -> None:
    book = _add_book(conn, tmp_path / "books/a.epub")
    ollama.replies = [CONTEXT_ERROR, '{"genres": ["Self-Help"]}']
    client = OllamaClient(host=ollama.host)
    stats = classify_tree(
        conn,
        tmp_path / "books",
        client=client,
        genres=GENRES,
        report=lambda _line: None,
    )
    assert stats.classified == 1
    assert _genre(conn, book) == ("Self-Help", GENRE_SOURCE)
    assert ollama.requests[0]["options"]["num_ctx"] == 8192
    assert ollama.requests[1]["options"]["num_ctx"] == 4096
    assert client.context_tokens == 4096


def test_repeated_context_overflow_fails_only_that_book(
    tmp_path: Path, conn, ollama
) -> None:
    book = _add_book(conn, tmp_path / "books/a.epub")
    ollama.replies = [CONTEXT_ERROR]
    stats = _run(conn, tmp_path / "books", ollama)
    assert stats.failed == 1
    assert _genre(conn, book) == (None, None)
    with pytest.raises(OllamaContextError):
        OllamaClient(host=ollama.host).choose_genres(
            build_messages(GENRES, title="T", authors="A", description=None, sample="x"),
            GENRES,
        )


def test_request_contents(tmp_path: Path, conn, ollama) -> None:
    _add_book(conn, tmp_path / "books/Quest.epub")
    _run(conn, tmp_path / "books", ollama)
    request = ollama.requests[0]
    prompt = request["messages"][1]["content"]
    assert request["model"] == DEFAULT_MODEL
    assert request["think"] is False
    schema = request["format"]["properties"]["genres"]
    assert schema["items"]["enum"] == GENRES
    assert (schema["minItems"], schema["maxItems"]) == (1, 3)
    assert "Quest" in prompt and "Ann Author" in prompt and "wizard" in prompt


def test_invalid_reply_is_corrected_on_retry(tmp_path: Path, conn, ollama) -> None:
    book = _add_book(conn, tmp_path / "books/a.epub")
    ollama.replies = ['{"genres": ["Steampunk"]}', '{"genres": ["Science Fiction"]}']
    _run(conn, tmp_path / "books", ollama)
    assert _genre(conn, book)[0] == "Science Fiction"
    assert "Steampunk" in ollama.requests[1]["messages"][2]["content"]


def test_failed_book_is_left_alone_and_the_run_continues(
    tmp_path: Path, conn, ollama
) -> None:
    root = tmp_path / "books"
    invalid = _add_book(conn, root / "a.epub", genre="Horror", source="auto")
    server_error = _add_book(conn, root / "b.epub")
    good = _add_book(conn, root / "c.epub")
    ollama.replies = ["Steampunk", "Steampunk", 500, '{"genres": ["Drama"]}']

    stats = _run(conn, root, ollama)

    assert _genre(conn, invalid) == ("Horror", "auto")
    assert _genre(conn, server_error) == (None, None)
    assert _genre(conn, good) == ("Drama", GENRE_SOURCE)
    assert (stats.failed, stats.classified, stats.stopped) == (2, 1, None)


def test_run_stops_when_the_model_disappears(tmp_path: Path, conn, ollama) -> None:
    root = tmp_path / "books"
    for name in ("a", "b", "c"):
        _add_book(conn, root / f"{name}.epub")
    ollama.replies = ['{"genres": ["Drama"]}', 404]
    stats = _run(conn, root, ollama)
    assert (stats.classified, stats.failed) == (1, 1)
    assert stats.stopped and len(ollama.requests) == 2


def test_manual_edit_made_during_the_request_wins(
    tmp_path: Path, conn, ollama
) -> None:
    book = _add_book(conn, tmp_path / "books/a.epub")

    def edit() -> None:
        with sqlite3.connect(tmp_path / "library.db") as other:
            other.execute("UPDATE books SET genre = 'Law', genre_source = 'manual'")

    ollama.on_chat = edit
    stats = _run(conn, tmp_path / "books", ollama)
    assert _genre(conn, book) == ("Law", "manual")
    assert (stats.classified, stats.kept_manual) == (0, 1)


def test_check_model(ollama) -> None:
    OllamaClient(host=ollama.host).check_model()
    with pytest.raises(OllamaUnavailableError, match="Installed: huihui_ai"):
        OllamaClient(model="other", host=ollama.host).check_model()


def test_unreachable_server_and_timeout_are_distinguished(ollama) -> None:
    with pytest.raises(OllamaUnavailableError, match="cannot reach"):
        OllamaClient(host="http://127.0.0.1:1").check_model()

    release = threading.Event()
    ollama.on_chat = lambda: release.wait(5)
    try:
        with pytest.raises(OllamaError, match="no reply within") as caught:
            OllamaClient(host=ollama.host, timeout=0.2).choose_genres([], GENRES)
        assert not isinstance(caught.value, OllamaUnavailableError)
    finally:
        release.set()


def test_script_arguments() -> None:
    spec = importlib.util.spec_from_file_location(
        "classify_ollama_script", PROJECT_ROOT / "classify_ollama.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    args = module.parse_args(["/media/books"])
    assert (args.directory, args.force, args.dry_run) == (Path("/media/books"), False, False)
    assert args.model == "huihui_ai/gemma-4-abliterated:12b"
    assert module.parse_args(["-f", "/media/books"]).force is True
    with pytest.raises(SystemExit):
        module.parse_args([])
