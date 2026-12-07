"""Optional integrations that stay strictly outside our own data model.

Today there is exactly one: :mod:`litman.integrations.zotero`. It is a *read-only*
neighbour — it probes an installed Zotero, snapshots its SQLite copy, and hands
bibliography over as BibLaTeX / RIS, or pushes a small batch through Zotero's own
localhost connector. It never writes ``zotero.sqlite`` and never edits ``prefs.js``.
"""

from __future__ import annotations

__all__ = ["zotero"]
