"""Patch statistics and work-type classification for Subway workers."""

from __future__ import annotations

import os


def patch_stats(patch_text: str) -> dict:
    """Extract added/removed line counts and modified file paths from a unified diff."""
    files: set[str] = set()
    lines_added = 0
    lines_removed = 0
    for line in (patch_text or "").splitlines():
        if line.startswith("diff --git "):
            parts = line.split(" b/", 1)
            if len(parts) == 2 and parts[1]:
                files.add(parts[1])
        elif line.startswith("+") and not line.startswith("+++"):
            lines_added += 1
        elif line.startswith("-") and not line.startswith("---"):
            lines_removed += 1
    return {
        "lines_added": lines_added,
        "lines_removed": lines_removed,
        "files": sorted(files),
    }


def classify(role: str, role_kind: str, files: list[str]) -> str:
    """Classify worker output into review, research, docs, test, fix, or build."""
    rk = (role_kind or "").lower()
    r = (role or "").lower()
    combined = f"{rk} {r}"
    if "review" in combined or "audit" in combined:
        return "review"
    if "research" in combined or "facts" in combined or "investigat" in combined:
        return "research"
    if files:
        if all(f.lower().endswith((".md", ".txt", ".rst")) for f in files):
            return "docs"
        if all(
            f.startswith("tests/")
            or "/tests/" in f
            or os.path.basename(f).startswith("test_")
            or os.path.basename(f).endswith(("_test.py", ".test.js", ".spec.ts"))
            for f in files
        ):
            return "test"
    if any(kw in r for kw in ("fix", "bug", "repair", "doctor")):
        return "fix"
    return "build"
