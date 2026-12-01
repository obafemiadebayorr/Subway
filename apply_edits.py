"""Model-free anchor edits: apply exact-text replacements with verify/commit."""

from __future__ import annotations

import os
import subprocess
from typing import Any


def _resolve_project_dir(project_dir: str) -> str:
    if project_dir:
        return os.path.realpath(project_dir)
    r = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=os.getcwd(),
        capture_output=True,
        text=True,
    )
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout or "git rev-parse failed").strip())
    return os.path.realpath(r.stdout.strip())


def _resolve_path(path: str, project_dir: str) -> str:
    if os.path.isabs(path):
        return os.path.realpath(path)
    return os.path.realpath(os.path.join(project_dir, path))


def _inside_project(resolved: str, project_dir: str) -> bool:
    proj = project_dir
    return resolved == proj or resolved.startswith(proj + os.sep)


def _tail_lines(text: str, n: int = 25) -> str:
    lines = text.splitlines()
    return "\n".join(lines[-n:])


def t_apply_edits(edits: list[dict[str, Any]], verify: str = "", commit: str = "", project_dir: str = "") -> str:
    try:
        proj = _resolve_project_dir(project_dir)
    except Exception as e:
        return f"Error: {e}"

    if not isinstance(edits, list):
        return "Error: edits must be a list"

    # Pass 1: validate only, change nothing. Edits to the same file apply in order to one
    # evolving copy, so a later edit sees (and keeps) the earlier ones.
    resolved_paths: list[str] = []
    originals: list[str] = []
    current: dict[str, str] = {}
    for i, edit in enumerate(edits):
        if not isinstance(edit, dict):
            return f"Error: edit {i}: invalid edit"
        path = edit.get("path")
        old = edit.get("old")
        new = edit.get("new")
        if not isinstance(path, str) or not isinstance(old, str) or not isinstance(new, str):
            return f"Error: edit {i} ({path!r}): path/old/new must be strings"
        rp = _resolve_path(path, proj)
        if not _inside_project(rp, proj):
            return f"Error: edit {i} ({path}): path outside project"
        if not os.path.exists(rp):
            return f"Error: edit {i} ({path}): file not found"
        if not os.path.isfile(rp):
            return f"Error: edit {i} ({path}): not a file"
        if rp not in current:
            try:
                with open(rp, "r", encoding="utf-8", newline="") as f:
                    content = f.read()
            except Exception as e:
                return f"Error: edit {i} ({path}): {e}"
            resolved_paths.append(rp)
            originals.append(content)
            current[rp] = content
        count = current[rp].count(old)
        if count != 1:
            return f"Error: edit {i} ({path}): old text found {count} times"
        current[rp] = current[rp].replace(old, new, 1)

    # Pass 2: write each file once.
    for i, rp in enumerate(resolved_paths):
        try:
            with open(rp, "w", encoding="utf-8", newline="") as f:
                f.write(current[rp])
        except Exception as e:
            # Best-effort restore already-written files.
            for j in range(i):
                try:
                    with open(resolved_paths[j], "w", encoding="utf-8", newline="") as f:
                        f.write(originals[j])
                except Exception:
                    pass
            return f"Error: {os.path.relpath(rp, proj)}: write failed: {e}"

    def _restore_all() -> None:
        for rp, orig in zip(resolved_paths, originals):
            try:
                with open(rp, "w", encoding="utf-8", newline="") as f:
                    f.write(orig)
            except Exception:
                pass

    result = f"Applied {len(edits)} edit(s) to {', '.join(edit.get('path', '') for edit in edits)}"

    if verify:
        r = subprocess.run(
            verify,
            shell=True,
            cwd=proj,
            capture_output=True,
            text=True,
            timeout=600,
        )
        if r.returncode != 0:
            _restore_all()
            out = (r.stdout or "") + (("\n" + r.stderr) if r.stderr else "")
            tail = _tail_lines(out, 25)
            msg = "Reverted: verify failed"
            if tail:
                msg += "\n" + tail
            return msg
        result += "; verify ok"

    if commit:
        add_cmd = ["git", "add", "--"] + resolved_paths
        r = subprocess.run(add_cmd, cwd=proj, capture_output=True, text=True)
        if r.returncode != 0:
            _restore_all()
            return f"Error: git add failed: {(r.stderr or r.stdout).strip()}"
        r = subprocess.run(
            ["git", "commit", "-q", "-m", commit],
            cwd=proj,
            capture_output=True,
            text=True,
        )
        if r.returncode != 0:
            _restore_all()
            return f"Error: git commit failed: {(r.stderr or r.stdout).strip()}"
        sha = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=proj,
            capture_output=True,
            text=True,
        )
        short_sha = sha.stdout.strip() if sha.returncode == 0 else "unknown"
        result += f"; committed {short_sha}"

    return result
