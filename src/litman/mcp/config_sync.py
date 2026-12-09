"""Portable, non-destructive MCP auto-configuration (V3.4 Wave 21).

The desktop shell ships a real ``stdio`` MCP server, but an MCP server is only
useful when the agent runtime knows how to start it. This module writes the one
file every supported client reads — ``<portable_root>/.mcp.json`` — and it writes
it the way a guest should: **only** the ``litman`` entry is ever touched.

Three boundaries:

* **Never destroy somebody else's work.** A user may already have ``github``,
  ``playwright`` or a private server in that file. Those entries, their order and
  every unknown top-level key are preserved byte-for-byte in meaning.
* **Never "repair" broken JSON.** A half-merged config is worse than a missing
  one: a client that cannot parse the file silently loses *all* servers. A
  corrupt file is reported, left untouched, and the caller decides.
* **Never guess the command.** A portable deployment runs ``litman-cli.exe`` next
  to the EXEs; a source checkout runs ``python -m litman.cli`` with
  ``PYTHONPATH`` pointing at ``src``. Both shapes are produced here so a user can
  paste the entry into any client by hand.

V3.6 Wave 25 adds one dimension: **where** the file is written. Every supported
client discovers ``.mcp.json`` by walking up from its *own* working directory, so
a sidebar agent launched inside ``campus_lit_dir`` never sees the copy in
``portable_root``. ``target_dir`` writes the same entry — still pointing
``command`` and ``--portable-root`` at ``portable_root`` — into the directory the
agent actually starts in. The file's *location* may move; the server it describes
never does.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

#: The file every supported client (Claude Code, CodeBuddy, Cursor, …) reads when
#: it is started from the workspace root.
MCP_CONFIG_FILENAME = ".mcp.json"

#: The key under ``mcpServers``. Stable: skills and docs refer to it by name.
SERVER_NAME = "litman"

#: The packaged CLI. A portable root always has it next to the GUI EXEs.
CLI_EXE_NAME = "litman-cli.exe"


def _entry(command: str, args: list, *, env: dict | None = None) -> dict:
    entry = {"command": str(command), "args": list(args)}
    if env:
        entry["env"] = dict(env)
    return entry


def build_mcp_server_entry(portable_root: Path | str,
                           cli_path: Path | str | None = None) -> dict:
    """The ``mcpServers.litman`` value for this deployment.

    Order of preference:

    1. an explicit ``cli_path`` (tests, custom installs);
    2. ``<portable_root>/litman-cli.exe`` — the packaged build;
    3. a frozen interpreter next to a ``litman-cli.exe`` sibling;
    4. source mode: ``sys.executable -m litman.cli`` with ``PYTHONPATH`` set to
       the sibling ``src`` directory, so an MCP client started in any working
       directory can still import the package.
    """
    root = Path(portable_root).expanduser()
    if cli_path:
        return _entry(cli_path, ["mcp", "--portable-root", str(root)])

    packaged = root / CLI_EXE_NAME
    executable = Path(sys.executable)
    if packaged.is_file():
        return _entry(packaged, ["mcp", "--portable-root", str(root)])
    if getattr(sys, "frozen", False):
        sibling = executable.with_name(CLI_EXE_NAME)
        command = sibling if sibling.is_file() else executable
        return _entry(command, ["mcp", "--portable-root", str(root)])

    args = ["-m", "litman.cli", "mcp", "--portable-root", str(root)]
    src_dir = Path(__file__).resolve().parents[2]
    env = {"PYTHONPATH": str(src_dir)} if (src_dir / "litman").is_dir() else None
    return _entry(executable, args, env=env)


def _config_path(directory: Path | str) -> Path:
    """``<directory>/.mcp.json`` — the only file this module ever writes."""
    return Path(directory).expanduser() / MCP_CONFIG_FILENAME


def _target(portable_root: Path | str, target_dir: Path | str | None) -> Path:
    """Where the config lives; ``None`` means "next to the portable root".

    Kept in one place so the read, the merge and the atomic write can never
    disagree about which file they are looking at.
    """
    if target_dir is None:
        return _config_path(portable_root)
    return _config_path(target_dir)


def read_mcp_config(portable_root: Path | str, *,
                    target_dir: Path | str | None = None) -> dict:
    """Read the existing ``.mcp.json`` without ever rewriting it.

    Returns ``{exists, ok, payload, path, error?, detail?}``. ``ok`` is about the
    *file*: a missing file is ``ok`` (there is nothing corrupt about it), a file
    that is not a JSON object is the only hard failure.

    ``target_dir`` only moves *which* file is read. It never changes the entry
    that would be written: that always describes ``portable_root``.
    """
    path = _target(portable_root, target_dir)
    report = {"exists": path.is_file(), "ok": True, "payload": {}, "path": str(path)}
    if not report["exists"]:
        return report
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        report.update({"ok": False, "error": "E_MCP_CONFIG_READ", "detail": str(exc)})
        return report
    if not text.strip():
        return report
    try:
        payload = json.loads(text)
    except ValueError as exc:
        report.update({"ok": False, "error": "E_MCP_CONFIG_CORRUPT", "detail": str(exc)})
        return report
    if not isinstance(payload, dict):
        report.update({"ok": False, "error": "E_MCP_CONFIG_CORRUPT",
                       "detail": "top-level JSON value must be an object"})
        return report
    report["payload"] = payload
    return report


def _servers_from(payload: dict) -> dict:
    servers = payload.get("mcpServers")
    if servers is None:
        return {}
    if not isinstance(servers, dict):
        raise ValueError("mcpServers must be an object")
    return servers


def merged_payload(portable_root: Path | str,
                   cli_path: Path | str | None = None, *,
                   target_dir: Path | str | None = None) -> dict:
    """The full config a user could paste, with their other servers kept.

    Raises ``ValueError`` only when an existing file is corrupt or its
    ``mcpServers`` is not an object — the same two cases :func:`sync_mcp_config`
    refuses to write through.

    The merge source is ``target_dir`` (the workspace copy) when given; the
    resulting ``litman`` entry still points at ``portable_root``.
    """
    current = read_mcp_config(portable_root, target_dir=target_dir)
    if not current["ok"]:
        raise ValueError(current.get("detail") or current.get("error") or "invalid config")
    payload = dict(current["payload"])
    servers = _servers_from(payload)
    servers = dict(servers)
    servers[SERVER_NAME] = build_mcp_server_entry(portable_root, cli_path)
    payload["mcpServers"] = servers
    return payload


def sync_mcp_config(portable_root: Path | str,
                    cli_path: Path | str | None = None, *,
                    target_dir: Path | str | None = None) -> dict:
    """Merge ``mcpServers.litman`` into ``.mcp.json``.

    ``target_dir`` selects the destination directory; it defaults to
    ``portable_root``, so every existing caller keeps its behaviour. When the
    sidebar agent runs in a different working directory (``campus_lit_dir``) the
    caller passes that directory and the agent finds the server it was promised.

    * an unchanged entry is reported as ``written: False`` and nothing is touched;
    * a corrupt file is **left exactly as it was**, with a stable code;
    * an atomic replace (temp file + ``os.replace``) means a crash never leaves a
      half-written config behind.
    """
    root = Path(portable_root).expanduser()
    path = _target(root, target_dir)
    entry = build_mcp_server_entry(root, cli_path)
    current = read_mcp_config(root, target_dir=target_dir)
    if current["exists"] and not current["ok"]:
        return {"ok": False, "written": False, "path": str(path), "server": entry,
                "error": current.get("error") or "E_MCP_CONFIG_CORRUPT",
                "detail": current.get("detail") or "",
                "note": "existing file left untouched; fix it by hand and retry"}

    payload = dict(current["payload"])
    try:
        servers = dict(_servers_from(payload))
    except ValueError as exc:
        return {"ok": False, "written": False, "path": str(path), "server": entry,
                "error": "E_MCP_CONFIG_SHAPE", "detail": str(exc),
                "note": "existing file left untouched; mcpServers must be an object"}
    previous = servers.get(SERVER_NAME)
    servers[SERVER_NAME] = entry
    payload["mcpServers"] = servers

    if previous == entry and current["exists"]:
        return {"ok": True, "written": False, "path": str(path), "server": entry,
                "servers": sorted(servers), "note": "already up to date"}

    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    tmp = path.with_name(path.name + ".tmp")
    try:
        # The *destination* directory, not the portable root: a workspace copy
        # may live on another drive, and creating the wrong directory there would
        # be a pointless side effect.
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(text, encoding="utf-8", newline="\n")
        os.replace(str(tmp), str(path))
    except OSError as exc:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        return {"ok": False, "written": False, "path": str(path), "server": entry,
                "error": "E_MCP_CONFIG_WRITE", "detail": str(exc)}
    return {"ok": True, "written": True, "path": str(path), "server": entry,
            "servers": sorted(servers), "note": "merged without touching other servers"}


def config_json(portable_root: Path | str,
                cli_path: Path | str | None = None) -> str:
    """Pretty, paste-ready JSON. Raises ``ValueError`` on a corrupt existing file."""
    return json.dumps(merged_payload(portable_root, cli_path),
                      ensure_ascii=False, indent=2) + "\n"
