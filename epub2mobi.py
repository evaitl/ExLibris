#!/usr/bin/env python3
"""Convert EPUB(s) to Kindle MOBI/AZW3 with covers for sideload (Scribe/Colorsoft)."""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

# Kindle Colorsoft / 2024 Scribe connect over MTP and hide system/thumbnails.
# Library covers only show for personal documents (PDOC). Calibre's
# --share-not-sync tags the file as PDOC so the device uses the embedded cover.
#
# Default to AZW3: modern Kindles (Colorsoft/Scribe) often open classic MOBI as
# blank pages even when Calibre can read the same file. MOBI remains available
# via --format mobi for older devices.
COMMON_OPTIONS = (
    "--output-profile=tablet",
    "--prefer-metadata-cover",
    "--share-not-sync",
)
MOBI_OPTIONS = (
    "--mobi-file-type=both",
)
OUTPUT_MODE = 0o644
SUPPORTED_FORMATS = ("azw3", "mobi")
DEFAULT_FORMAT = "azw3"


def find_tool(name: str, explicit: str | None) -> str:
    if explicit:
        path = Path(explicit).expanduser()
        if not path.is_file():
            raise FileNotFoundError(f"{name} not found: {path}")
        return str(path.resolve())
    found = shutil.which(name)
    if not found:
        raise FileNotFoundError(
            f"{name} not found on PATH (install Calibre or pass --{name})"
        )
    return found


def iter_epubs(target: Path) -> list[Path]:
    target = target.expanduser().resolve()
    if target.is_file():
        if target.suffix.lower() != ".epub":
            raise ValueError(f"not an EPUB file: {target}")
        return [target]
    if not target.is_dir():
        raise FileNotFoundError(f"not found: {target}")
    return sorted(
        path.resolve()
        for path in target.rglob("*")
        if path.is_file() and path.suffix.lower() == ".epub"
    )


def extract_cover(epub: Path, dest: Path, *, ebook_meta_cmd: str) -> bool:
    result = subprocess.run(
        [ebook_meta_cmd, str(epub), "--get-cover", str(dest)],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode == 0 and dest.is_file() and dest.stat().st_size > 0


def output_path_for(
    epub: Path,
    *,
    fmt: str,
    output_dir: Path | None,
) -> Path:
    name = f"{epub.stem}.{fmt}"
    if output_dir is None:
        return epub.with_name(name)
    return output_dir / name


def convert_options(fmt: str) -> list[str]:
    options = list(COMMON_OPTIONS)
    if fmt == "mobi":
        options.extend(MOBI_OPTIONS)
    return options


def convert_one(
    epub: Path,
    dest: Path,
    *,
    convert_cmd: str,
    meta_cmd: str,
    fmt: str,
    dry_run: bool,
    force: bool,
    verbose: bool,
) -> bool:
    if dry_run:
        print(f"would convert: {epub} -> {dest}")
        return True

    if dest.exists() and not force:
        if verbose:
            print(f"skip existing: {dest}")
        return True

    dest.parent.mkdir(parents=True, exist_ok=True)
    temp_out: Path | None = None
    temp_cover: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            suffix=f".{fmt}",
            dir=dest.parent,
            delete=False,
        ) as handle:
            temp_out = Path(handle.name)

        with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as cover_handle:
            temp_cover = Path(cover_handle.name)

        options = convert_options(fmt)
        if extract_cover(epub, temp_cover, ebook_meta_cmd=meta_cmd):
            options.extend(["--cover", str(temp_cover)])
        elif verbose:
            print(f"no cover extracted: {epub}", file=sys.stderr)

        result = subprocess.run(
            [convert_cmd, str(epub), str(temp_out), *options],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            raise RuntimeError(detail or f"exit code {result.returncode}")
        if not temp_out.is_file() or temp_out.stat().st_size == 0:
            raise RuntimeError("ebook-convert produced no output")

        os.replace(temp_out, dest)
        temp_out = None
        os.chmod(dest, OUTPUT_MODE)
        if verbose:
            print(f"converted: {dest}")
        return True
    except (OSError, RuntimeError) as exc:
        print(f"failed: {epub}: {exc}", file=sys.stderr)
        return False
    finally:
        for path in (temp_out, temp_cover):
            if path is not None and path.is_file():
                try:
                    path.unlink()
                except OSError:
                    pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Convert one EPUB or all EPUBs under a directory to Kindle MOBI/AZW3. "
            "Uses --share-not-sync (PDOC) so Colorsoft/Scribe library covers show "
            "when sideloaded over USB/MTP."
        )
    )
    parser.add_argument("target", type=Path, help="EPUB file or directory")
    parser.add_argument(
        "--format",
        "-f",
        choices=SUPPORTED_FORMATS,
        default=DEFAULT_FORMAT,
        help=(
            "Output format (default: azw3). AZW3 is required for reliable "
            "display on Colorsoft/Scribe; classic MOBI often opens blank."
        ),
    )
    parser.add_argument(
        "--output-dir",
        "-o",
        type=Path,
        default=None,
        help="Write outputs here (default: same directory as each EPUB)",
    )
    parser.add_argument("--ebook-convert", default=None, help="Path to ebook-convert")
    parser.add_argument("--ebook-meta", default=None, help="Path to ebook-meta")
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite existing .mobi/.azw3 files",
    )
    parser.add_argument("-n", "--dry-run", action="store_true")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)

    try:
        convert_cmd = find_tool("ebook-convert", args.ebook_convert)
        meta_cmd = find_tool("ebook-meta", args.ebook_meta)
        epubs = iter_epubs(args.target)
    except (FileNotFoundError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    if not epubs:
        print(f"No EPUB files under {args.target.expanduser().resolve()}")
        return 0

    output_dir = args.output_dir.expanduser().resolve() if args.output_dir else None
    if output_dir is not None and not args.dry_run:
        output_dir.mkdir(parents=True, exist_ok=True)

    if args.format == "mobi" and not args.dry_run:
        print(
            "warning: classic MOBI often opens blank on Kindle Colorsoft/Scribe; "
            "prefer the default --format azw3",
            file=sys.stderr,
        )

    ok = failed = 0
    total = len(epubs)
    for index, epub in enumerate(epubs, start=1):
        dest = output_path_for(epub, fmt=args.format, output_dir=output_dir)
        if not args.verbose and not args.dry_run and total > 1:
            width = len(str(total))
            print(f"[{index:>{width}}/{total}] {epub.name}", flush=True)
        if convert_one(
            epub,
            dest,
            convert_cmd=convert_cmd,
            meta_cmd=meta_cmd,
            fmt=args.format,
            dry_run=args.dry_run,
            force=args.force,
            verbose=args.verbose,
        ):
            ok += 1
        else:
            failed += 1

    verb = "would convert" if args.dry_run else "converted"
    print(f"{verb} {ok} EPUB(s) to {args.format}; failed {failed} of {total}.")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
