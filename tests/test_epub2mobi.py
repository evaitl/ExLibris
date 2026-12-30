"""Tests for epub2mobi conversion helpers."""

from __future__ import annotations

import importlib.util
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

from exlibris.config import PROJECT_ROOT


def _load_epub2mobi():
    script = PROJECT_ROOT / "epub2mobi.py"
    spec = importlib.util.spec_from_file_location("epub2mobi_test", script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


epub2mobi = _load_epub2mobi()


def test_epub2mobi_keeps_shebang() -> None:
    first = (PROJECT_ROOT / "epub2mobi.py").read_text().splitlines()[0]
    assert first == "#!/usr/bin/env python3"


def test_default_format_is_mobi() -> None:
    assert epub2mobi.DEFAULT_FORMAT == "mobi"


def test_output_path_default_and_output_dir(tmp_path: Path) -> None:
    epub = tmp_path / "Book Title.epub"
    assert epub2mobi.output_path_for(epub, fmt="mobi", output_dir=None) == (
        tmp_path / "Book Title.mobi"
    )
    out = tmp_path / "kindle"
    assert epub2mobi.output_path_for(epub, fmt="azw3", output_dir=out) == (
        out / "Book Title.azw3"
    )


def test_convert_options_include_kindle_safe_flags() -> None:
    mobi = epub2mobi.convert_options("mobi")
    assert "--share-not-sync" in mobi
    assert "--output-profile=tablet" in mobi
    assert "--prefer-metadata-cover" in mobi
    assert "--expand-css" in mobi
    assert any(opt.startswith("--filter-css=") for opt in mobi)
    assert "--mobi-file-type=both" in mobi

    azw3 = epub2mobi.convert_options("azw3")
    assert "--share-not-sync" in azw3
    assert "--mobi-file-type=both" not in azw3


def test_prepare_epub_for_kindle_strips_override_css(tmp_path: Path) -> None:
    src = tmp_path / "book.epub"
    dst = tmp_path / "clean.epub"
    with zipfile.ZipFile(src, "w") as archive:
        archive.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        archive.writestr("OEBPS/override_v1.css", b".ucvMode-black { color: #fff; }")
        archive.writestr(
            "OEBPS/chapter.xhtml",
            b'<html><head><link rel="stylesheet" href="override_v1.css"/></head>'
            b"<body><p>hi</p></body></html>",
        )

    assert epub2mobi.prepare_epub_for_kindle(src, dst) is True
    with zipfile.ZipFile(dst, "r") as archive:
        css = archive.read("OEBPS/override_v1.css").decode()
        html = archive.read("OEBPS/chapter.xhtml").decode()
    assert "ucvMode-black" not in css
    assert "override_v1.css" not in html
    assert "<p>hi</p>" in html


def test_convert_one_passes_cover_and_writes_dest(tmp_path: Path) -> None:
    epub = tmp_path / "book.epub"
    with zipfile.ZipFile(epub, "w") as archive:
        archive.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        archive.writestr("OEBPS/chapter.xhtml", b"<html><body><p>hi</p></body></html>")
    dest = tmp_path / "book.azw3"

    def fake_run(args, **_kwargs):
        cmd = args[0]
        if "ebook-meta" in cmd:
            cover = Path(args[args.index("--get-cover") + 1])
            cover.write_bytes(b"jpeg-bytes")
            return MagicMock(returncode=0, stdout="", stderr="")
        out = Path(args[2])
        assert "--share-not-sync" in args
        assert "--cover" in args
        assert "--extra-css" in args
        assert "--expand-css" in args
        out.write_bytes(b"azw3-bytes")
        return MagicMock(returncode=0, stdout="", stderr="")

    with patch.object(epub2mobi.subprocess, "run", side_effect=fake_run):
        assert epub2mobi.convert_one(
            epub,
            dest,
            convert_cmd="/usr/bin/ebook-convert",
            meta_cmd="/usr/bin/ebook-meta",
            fmt="azw3",
            dry_run=False,
            force=True,
            verbose=False,
        )

    assert dest.read_bytes() == b"azw3-bytes"


def test_convert_one_skips_existing_without_force(tmp_path: Path) -> None:
    epub = tmp_path / "book.epub"
    epub.write_bytes(b"epub")
    dest = tmp_path / "book.azw3"
    dest.write_bytes(b"existing")

    with patch.object(epub2mobi.subprocess, "run") as run:
        assert epub2mobi.convert_one(
            epub,
            dest,
            convert_cmd="/usr/bin/ebook-convert",
            meta_cmd="/usr/bin/ebook-meta",
            fmt="azw3",
            dry_run=False,
            force=False,
            verbose=False,
        )
        run.assert_not_called()
    assert dest.read_bytes() == b"existing"
