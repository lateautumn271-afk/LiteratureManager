"""Build the Windows portable EXE (A-29) with PyInstaller.

Non-.py resources must be added explicitly: ``package-data`` has no effect on a
frozen bundle, and a missing ``schema.sql`` fails at startup, not at build time.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP_NAME = "LiteratureManager"

# source -> destination inside the bundle (Windows uses ';' as the separator)
DATA = (
    (ROOT / "src" / "litman" / "store" / "schema.sql", "litman/store"),
    (ROOT / "src" / "litman" / "db" / "schema_v1.sql", "litman/db"),
    (ROOT / "src" / "litman" / "tui" / "workbench.tcss", "litman/tui"),
    # The vendored downloader is not an importable package: intake/doi.py appends
    # this directory to sys.path at runtime, so it must ship as data as well.
    (ROOT / "src" / "litman" / "_vendor", "litman/_vendor"),
)


def build(*, clean: bool = False) -> dict:
    missing = [str(src) for src, _ in DATA if not (src.is_file() or src.is_dir())]
    if missing:
        raise SystemExit("missing resources: %s" % ", ".join(missing))

    try:
        import PyInstaller  # noqa: F401
    except ImportError:
        raise SystemExit("PyInstaller is not installed: python -m pip install pyinstaller")

    args = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--onedir", "--console",
        "--name", APP_NAME,
        "--distpath", str(ROOT / "dist"),
        "--workpath", str(ROOT / "build"),
        "--specpath", str(ROOT / "build"),
        "--paths", str(ROOT / "src"),
        "--collect-submodules", "litman",
        "--hidden-import", "pymupdf",
        "--hidden-import", "sqlite3",
    ]
    if _has("textual"):
        args += ["--collect-submodules", "textual", "--hidden-import", "textual"]
    if clean:
        args.append("--clean")
    for source, dest in DATA:
        args += ["--add-data", "%s;%s" % (source, dest)]
    args.append(str(ROOT / "main.py"))

    completed = subprocess.run(args, cwd=str(ROOT))
    if completed.returncode != 0:
        raise SystemExit("PyInstaller failed with exit code %d" % completed.returncode)

    exe = ROOT / "dist" / APP_NAME / (APP_NAME + ".exe")
    if not exe.is_file():
        raise SystemExit("expected executable not found: %s" % exe)
    return {"exe": str(exe), "bytes": exe.stat().st_size,
            "folder_bytes": sum(p.stat().st_size for p in exe.parent.rglob("*") if p.is_file())}


def _has(module: str) -> bool:
    import importlib.util
    return importlib.util.find_spec(module) is not None


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--clean", action="store_true")
    args = parser.parse_args(argv)
    result = build(clean=args.clean)
    print("built: %(exe)s (%(bytes)d bytes)" % result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
