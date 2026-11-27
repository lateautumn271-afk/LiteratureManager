"""A-29: compare the source CLI with the frozen EXE over the same offline chain.

Both sides run in their own temporary working directory and their own portable
root, so any accidental write to %APPDATA% or to the repo would show up as a
difference in the portable tree.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
EXE = ROOT / "dist" / "LiteratureManager" / "LiteratureManager.exe"
SAMPLE_DOIS = ROOT / "docs" / "examples" / "sample_dois.txt"
DOI = "10.7717/peerj.4375"
TITLE = "Structural variation of the human genome"
AUTHOR = "Sudmant"
YEAR = "2015"

# Fields that must match exactly between source and EXE.
EXPECT = {
    "init": ("ok", "settings_created"),
    "library": ("ok", "files_touched"),
    "intake": ("ok", "pending", "invalid_rows"),
    "validate": ("ok", "decision"),
    "manual": ("ok", "old_backup_kept"),
    "integrity": ("ok", "integrity", "tables_count"),
}


def _synth_pdf(path: Path) -> Path:
    import pymupdf
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 72), "doi:%s" % DOI, fontsize=12)
    page.insert_text((72, 96), "%s et al." % AUTHOR, fontsize=12)
    page.insert_text((72, 120), YEAR, fontsize=12)
    page.insert_text((72, 144), TITLE, fontsize=12)
    doc.save(str(path))
    doc.close()
    return path


def _last_json(text: str) -> dict:
    decoder = json.JSONDecoder()
    best = {}
    for index, char in enumerate(text):
        if char != "{":
            continue
        try:
            value, _ = decoder.raw_decode(text[index:])
        except ValueError:
            continue
        if isinstance(value, dict) and "ok" in value:
            best = value
    return best


def _run(command: list, cwd: Path) -> tuple:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT / "src")
    env["PYTHONIOENCODING"] = "utf-8"
    completed = subprocess.run(command, cwd=str(cwd), capture_output=True, env=env)
    stdout = completed.stdout.decode("utf-8", "replace")
    stderr = completed.stderr.decode("utf-8", "replace")
    return completed.returncode, _last_json(stdout), stderr


def _chain(runner: str, workdir: Path, portable: Path, library: Path, pdf: Path) -> dict:
    if runner == "source":
        base = [sys.executable, "-E", "-B", str(ROOT / "main.py")]
    else:
        base = [str(EXE)]

    steps = []
    plan = [
        ("init", ["init", "--portable-root", str(portable), "--json"]),
        ("library", ["library", "add", "--portable-root", str(portable), "--name", "TestLib",
                     "--path", str(library), "--json"]),
        ("intake", ["intake", "--input", str(SAMPLE_DOIS), "--library", "TestLib", "--json"]),
        ("validate", ["validate", "--file", str(pdf), "--doi", DOI, "--title", TITLE,
                      "--author", AUTHOR, "--year", YEAR, "--json"]),
        ("manual", ["manual-import", "--portable-root", str(portable), "--library", "TestLib",
                    "--file", str(pdf), "--doi", DOI, "--title", TITLE, "--author", AUTHOR,
                    "--year", YEAR, "--json"]),
        ("integrity", ["db", "integrity", "--portable-root", str(portable), "--json"]),
    ]
    for name, args in plan:
        code, payload, stderr = _run(base + args, workdir)
        steps.append({"step": name, "exit": code,
                      "fields": {key: payload.get(key) for key in EXPECT[name]},
                      "error": payload.get("error"), "stderr": stderr.strip()[:400]})
    return {"steps": steps}


def verify() -> dict:
    if not EXE.is_file():
        raise SystemExit("EXE not found: %s (run tools/build_portable_exe.py first)" % EXE)

    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        pdf = _synth_pdf(base / "synth.pdf")

        results = {}
        for runner in ("source", "exe"):
            workdir = base / ("cwd-" + runner)
            workdir.mkdir()
            portable = base / ("portable-" + runner)
            library = base / ("lib-" + runner)
            library.mkdir()
            results[runner] = _chain(runner, workdir, portable, library, pdf)
            results[runner]["portable_dirs"] = sorted(
                p.name for p in portable.iterdir() if p.is_dir()) if portable.is_dir() else []

    comparisons = []
    passed = 0
    for index, name in enumerate(EXPECT):
        left = results["source"]["steps"][index]
        right = results["exe"]["steps"][index]
        same_exit = left["exit"] == right["exit"]
        same_fields = left["fields"] == right["fields"]
        ok = same_exit and same_fields
        passed += 1 if ok else 0
        comparisons.append({"step": name, "match": ok, "source_exit": left["exit"],
                            "exe_exit": right["exit"], "source": left["fields"],
                            "exe": right["fields"]})

    digest = hashlib.sha256(EXE.read_bytes()).hexdigest()
    return {
        "exe": str(EXE),
        "exe_bytes": EXE.stat().st_size,
        "exe_sha256": digest,
        "steps": len(EXPECT),
        "passed": passed,
        "comparisons": comparisons,
        "portable_layout_equal": results["source"]["portable_dirs"] == results["exe"]["portable_dirs"],
        "portable_dirs": results["source"]["portable_dirs"],
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=None)
    args = parser.parse_args(argv)
    report = verify()
    text = json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True)
    if args.out:
        Path(args.out).write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0 if report["passed"] == report["steps"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
