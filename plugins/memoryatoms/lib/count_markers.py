"""count_markers.py — count markers in human-read docs: which docs carry them, and how to tell that a change only touched the numbers inside them.

A marker looks like `<!-- atom-total -->941<!-- /atom-total -->`. Card counts are recomputed from memory/_atom_index.json and
written by tools/sync_doc_counts.py (on every card write and before every background auto-commit); the skill count is written
by tools/skill-index.py. The numbers are generated output, not hand-written content.
Used by:
  - tools/sync_doc_counts.py: which docs to write (COUNT_MARKER_DOCS)
  - hooks/wg_vcs_sync.py: the background auto-commit only carries changes to these docs that differ in markers alone (EXTRA_DOC_MARKER_ONLY)
  - tools/install.py: when the --upgrade rebase stops on one of these docs it takes the upstream side; this tells whether the local side only changed markers (for the line it prints)
"""
from __future__ import annotations

import re

# Docs that embed count markers and get rewritten as cards are written (relative to the data root).
# History and minor docs are deliberately left out (so historical records are never rewritten).
COUNT_MARKER_DOCS = ("TECH.md", "TECH.zh-TW.md", "_AIDocs/_INDEX.md", "_AIDocs/DocIndex-System.md")

_MARKER_RE = re.compile(r"(<!-- ([a-z][a-z0-9-]*) -->).*?(<!-- /\2 -->)", re.S)


def strip_count_markers(text: str) -> str:
    """Drop what sits between each `<!-- x -->…<!-- /x -->` (line endings normalized to LF first);
    two texts that match after this differ only in the numbers inside the markers."""
    return _MARKER_RE.sub(r"\1\3", text.replace("\r\n", "\n"))
