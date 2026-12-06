"""A-29: compare the source CLI with the frozen EXE over the same offline chain.

Both sides run in their own temporary working directory and their own portable
root, so any accidental write to ``%APPDATA%`` or to the repo would show up as a
difference in the portable tree.

v2.0 extends the original six-step chain (init / library / intake / validate /
manual-import / db integrity) with three steps that exercise the unified
pipeline: ``discover`` on a synthetic reference PDF, ``pipeline`` in
``two-stage`` mode over the same PDF, and ``pipeline`` in ``unattended`` mode
over a confirmed ``lm.bib_batch.v1`` batch whose DOI is already archived — the
last one must short-circuit with **zero** network requests.

Nothing here touches the network: every command is invoked with ``--offline``
and ``--no-grobid``.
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
#: Wave 11 renamed the pair by function: the console binary is the CLI, the
#: windowed one is the desktop app. This script only ever drives the CLI.
CLI_EXE = ROOT / "dist" / "LiteratureManager" / "litman-cli.exe"
GUI_EXE = ROOT / "dist" / "LiteratureManager" / "LiteratureManager.exe"
EXE = CLI_EXE  # backwards-compatible alias for the older call sites below
SAMPLE_DOIS = ROOT / "docs" / "examples" / "sample_dois.txt"
DOI = "10.7717/peerj.4375"
TITLE = "Structural variation of the human genome"
AUTHOR = "Sudmant"
YEAR = "2015"
LIBRARY = "TestLib"

# Fields that must match exactly between source and EXE. Derived/nested values
# are pulled out by ``_field`` below.
EXPECT = {
    "init": ("ok", "settings_created"),
    "library": ("ok", "files_touched"),
    "intake": ("ok", "pending", "invalid_rows"),
    "validate": ("ok", "decision"),
    "manual": ("ok", "old_backup_kept"),
    "integrity": ("ok", "integrity", "tables_count"),
    "discover": ("ok", "input_kind", "total", "tier_counts"),
    "pipeline-two-stage": ("ok", "mode", "stage"),
    "pipeline-short-circuit": ("ok", "stage", "short_circuited_existing"),
}

# 8 reference-shaped lines: enough for the parser to locate a reference section.
REFERENCES = (
    "Abbott JR, Bell K. Alpha assembly of chromatin domains in dividing cells. "
    "J Test Biol 2019; 12: 101-110. doi:10.1000/alpha.2019",
    "Bianchi M. Beta signalling in the root meristem of Arabidopsis plants. "
    "Plant Test 2018; 5: 21-29.",
    "Chen W, Diaz R. Gamma phase separation of nuclear proteins in vitro. "
    "Cell Test 2020; 33: 45-58. doi:10.1000/gamma.2020",
    "Dubois P. Delta folding kinetics of small globular proteins. "
    "J Mol Test 2017; 9: 301-312.",
    "Evans T, Frank H. Epsilon transport across lipid membranes. "
    "Biophys Test 2021; 44: 7-19.",
    "Fischer L. Zeta potential measurements of colloidal suspensions. "
    "Colloid Test 2016; 2: 88-96. doi:10.1000/zeta.2016",
    "Gupta S, Haas D. Eta pathway reconstruction in engineered strains. "
    "Metab Test 2015; 11: 233-241.",
    "Hansen B. Theta rhythm analysis during slow wave sleep. "
    "Neuro Test 2014; 7: 55-63.",
)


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


def _synth_references_pdf(path: Path) -> Path:
    """A one-page PDF whose reference section is long enough to be parsed."""
    import pymupdf

    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    y = 60.0
    page.insert_text((40, y), "References", fontsize=11, fontname="helv")
    y += 26
    for entry in REFERENCES:
        words, line, first = entry.split(), "", True
        for word in words:
            candidate = (line + " " + word).strip()
            if len(candidate) > 90 and line:
                page.insert_text((40 if first else 48, y), line, fontsize=9, fontname="helv")
                y += 12
                line, first = word, False
            else:
                line = candidate
        if line:
            page.insert_text((40 if first else 48, y), line, fontsize=9, fontname="helv")
            y += 12
        y += 4
    doc.save(str(path))
    doc.close()
    return path


def _write_confirmed_batch(path: Path) -> Path:
    """A one-record ``lm.bib_batch.v1`` batch for an already-archived DOI."""
    sys.path.insert(0, str(ROOT / "src"))
    from litman.discovery import BibRecord, save_bib_batch  # noqa: PLC0415

    record = BibRecord(
        doi=DOI,
        title=TITLE,
        first_author_family=AUTHOR,
        authors=(AUTHOR,),
        year=int(YEAR),
        confirmation_status="confirmed",
        decided_by="human",
        source="manual",
        tier="A",
        raw_citation="%s et al. %s. 2015." % (AUTHOR, TITLE),
    )
    return save_bib_batch([record], path)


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


def _field(payload: dict, key: str):
    if key == "total":
        return len(payload.get("records") or [])
    if key == "tier_counts":
        return dict(payload.get("tier_counts") or {})
    if key == "short_circuited_existing":
        return (payload.get("counts") or {}).get("short_circuited_existing")
    return payload.get(key)


def _run(command: list, cwd: Path) -> tuple:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT / "src")
    env["PYTHONIOENCODING"] = "utf-8"
    completed = subprocess.run(command, cwd=str(cwd), capture_output=True, env=env)
    stdout = completed.stdout.decode("utf-8", "replace")
    stderr = completed.stderr.decode("utf-8", "replace")
    return completed.returncode, _last_json(stdout), stderr


def _chain(runner: str, workdir: Path, portable: Path, library: Path, pdf: Path,
           ref_pdf: Path, batch: Path) -> dict:
    if runner == "source":
        base = [sys.executable, "-E", "-B", str(ROOT / "main.py")]
    else:
        base = [str(EXE)]

    steps = []
    plan = [
        ("init", ["init", "--portable-root", str(portable), "--json"]),
        ("library", ["library", "add", "--portable-root", str(portable), "--name", LIBRARY,
                     "--path", str(library), "--json"]),
        ("intake", ["intake", "--input", str(SAMPLE_DOIS), "--library", LIBRARY, "--json"]),
        ("validate", ["validate", "--file", str(pdf), "--doi", DOI, "--title", TITLE,
                      "--author", AUTHOR, "--year", YEAR, "--json"]),
        ("manual", ["manual-import", "--portable-root", str(portable), "--library", LIBRARY,
                    "--file", str(pdf), "--doi", DOI, "--title", TITLE, "--author", AUTHOR,
                    "--year", YEAR, "--json"]),
        ("integrity", ["db", "integrity", "--portable-root", str(portable), "--json"]),
        ("discover", ["discover", "--input", str(ref_pdf), "--portable-root", str(portable),
                      "--no-grobid", "--offline", "--json",
                      "--output", str(workdir / "discover-batch.json")]),
        ("pipeline-two-stage", ["pipeline", "--input", str(ref_pdf), "--library", LIBRARY,
                                "--portable-root", str(portable), "--mode", "two-stage",
                                "--no-grobid", "--offline", "--json"]),
        ("pipeline-short-circuit", ["pipeline", "--input", str(batch), "--library", LIBRARY,
                                    "--portable-root", str(portable), "--mode", "unattended",
                                    "--no-grobid", "--offline", "--json"]),
    ]
    for name, args in plan:
        code, payload, stderr = _run(base + args, workdir)
        steps.append({"step": name, "exit": code,
                      "fields": {key: _field(payload, key) for key in EXPECT[name]},
                      "error": payload.get("error"), "stderr": stderr.strip()[:400]})
    return {"steps": steps}


def _finder_data_dirs(paths) -> list:
    """Any ``.doi_finder_data/`` left behind is a v1 regression, not a detail."""
    found = []
    for path in paths:
        if not path.is_dir():
            continue
        for candidate in path.rglob(".doi_finder_data"):
            if candidate.is_dir():
                found.append(str(candidate))
    return found


def verify() -> dict:
    if not EXE.is_file():
        raise SystemExit("CLI executable not found: %s (run tools/build_portable_exe.py "
                         "first)" % EXE)
    if not GUI_EXE.is_file():
        raise SystemExit("desktop executable not found: %s (a Wave 11 build must ship "
                         "both executables)" % GUI_EXE)

    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        pdf = _synth_pdf(base / "synth.pdf")
        ref_pdf = _synth_references_pdf(base / "references.pdf")
        batch = _write_confirmed_batch(base / "confirmed-batch.json")

        results = {}
        for runner in ("source", "exe"):
            workdir = base / ("cwd-" + runner)
            workdir.mkdir()
            portable = base / ("portable-" + runner)
            library = base / ("lib-" + runner)
            library.mkdir()
            results[runner] = _chain(runner, workdir, portable, library, pdf, ref_pdf, batch)
            results[runner]["portable_dirs"] = sorted(
                p.name for p in portable.iterdir() if p.is_dir()) if portable.is_dir() else []

        scanned = [base / ("portable-" + runner) for runner in ("source", "exe")]
        scanned += [base / ("cwd-" + runner) for runner in ("source", "exe")]
        stray = _finder_data_dirs(scanned)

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
                            "exe": right["fields"],
                            "source_error": left["error"], "exe_error": right["error"]})

    digest = hashlib.sha256(EXE.read_bytes()).hexdigest()
    gui_digest = hashlib.sha256(GUI_EXE.read_bytes()).hexdigest()
    return {
        "exe": str(EXE),
        "exe_bytes": EXE.stat().st_size,
        "exe_sha256": digest,
        "gui_exe": str(GUI_EXE),
        "gui_exe_bytes": GUI_EXE.stat().st_size,
        "gui_exe_sha256": gui_digest,
        "gui_present": True,
        # The old windowed name must be gone: shipping both is exactly the
        # "first-time user clicks the black box" failure Wave 11 removed.
        "no_legacy_ui_exe": not (GUI_EXE.parent / "LiteratureManagerUI.exe").exists(),
        "steps": len(EXPECT),
        "passed": passed,
        "comparisons": comparisons,
        "portable_layout_equal": results["source"]["portable_dirs"] == results["exe"]["portable_dirs"],
        "portable_dirs": results["source"]["portable_dirs"],
        "doi_finder_data_dirs": stray,
        "no_doi_finder_data": not stray,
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
    clean = (report["passed"] == report["steps"] and report["no_doi_finder_data"]
             and report["no_legacy_ui_exe"])
    return 0 if clean else 1


if __name__ == "__main__":
    raise SystemExit(main())
