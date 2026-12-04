#!/usr/bin/env python3
"""Build a cross-platform Kodi addon ZIP (POSIX / paths, 0644 perms, single root dir)."""

from __future__ import annotations

import argparse
import os
import sys
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

EXCLUDE_DIRS = frozenset(
    {
        ".git",
        ".github",
        ".idea",
        ".pytest_cache",
        ".vscode",
        "__pycache__",
        "scripts",
        "tests",
        "tools",
    }
)
EXCLUDE_FILES = frozenset(
    {
        ".gitattributes",
        ".gitignore",
        "kodi.log",
        "requirements-dev.txt",
    }
)
EXCLUDE_SUFFIXES = (".pyc", ".pyo", ".log", ".zip")


def read_addon_metadata(repo_dir: Path) -> tuple[str, str]:
    addon_xml = repo_dir / "addon.xml"
    raw = addon_xml.read_bytes()
    if raw.startswith(b"\xef\xbb\xbf"):
        raise ValueError("addon.xml must not have a UTF-8 BOM")
    root = ET.fromstring(raw)
    addon_id = (root.attrib.get("id") or "").strip()
    version = (root.attrib.get("version") or "").strip()
    if not addon_id or not version:
        raise ValueError("addon.xml is missing id or version attributes")
    return addon_id, version


def build_addon_zip(repo_dir: Path, out_path: Path | None = None, out_dir: Path | None = None) -> Path:
    addon_id, version = read_addon_metadata(repo_dir)
    if out_path is None:
        target_dir = out_dir if out_dir is not None else repo_dir.parent
        target_dir.mkdir(parents=True, exist_ok=True)
        out_path = target_dir / f"{addon_id}-{version}.zip"
    else:
        out_path.parent.mkdir(parents=True, exist_ok=True)

    count = 0
    with zipfile.ZipFile(out_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for current_root, dirs, files in os.walk(repo_dir):
            dirs[:] = sorted(d for d in dirs if d not in EXCLUDE_DIRS)
            for fname in sorted(files):
                if fname in EXCLUDE_FILES or fname.endswith(EXCLUDE_SUFFIXES):
                    continue
                full = Path(current_root) / fname
                rel = full.relative_to(repo_dir).as_posix()
                arc = f"{addon_id}/{rel}"
                info = zipfile.ZipInfo(arc)
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = (0o644 & 0xFFFF) << 16
                zf.writestr(info, full.read_bytes())
                count += 1

    with zipfile.ZipFile(out_path, "r") as zf:
        bad = zf.testzip()
        if bad is not None:
            raise RuntimeError(f"Corrupt ZIP member: {bad}")
        names = zf.namelist()
        if any("\\" in name for name in names):
            raise RuntimeError("ZIP contains Windows backslash separators")
        expected_xml = f"{addon_id}/addon.xml"
        if expected_xml not in names:
            raise RuntimeError(f"ZIP is missing {expected_xml}")
        top_entries = {name.split("/", 1)[0] for name in names}
        if top_entries != {addon_id}:
            raise RuntimeError(f"Unexpected top-level ZIP entries: {sorted(top_entries)}")

    print(
        f"Built {out_path} ({out_path.stat().st_size} bytes, {count} files, "
        f"id={addon_id}, version={version})"
    )
    return out_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build universal Kodi addon ZIP")
    parser.add_argument(
        "--repo",
        type=Path,
        default=Path(__file__).resolve().parent.parent,
        help="Path to addon repository root",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Explicit output .zip file path",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=None,
        help="Output directory (defaults to parent of repo)",
    )
    args = parser.parse_args(argv)
    build_addon_zip(args.repo.resolve(), out_path=args.out, out_dir=args.out_dir)
    return 0


if __name__ == "__main__":
    sys.exit(main())
