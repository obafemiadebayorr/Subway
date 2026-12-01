"""Model-free code finder."""
from __future__ import annotations

import ast
import os
import re
import subprocess
from typing import Any


_JS_SYM_RE = re.compile(
    r"^\s*(?:export\s+)?(?:async\s+)?function\s+(\w+)"
    r"|^\s*(?:const|let)\s+(\w+)\s*=\s*(?:async\s*)?\("
)


def _default_project_dir() -> str:
    try:
        r = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=os.getcwd(),
            capture_output=True,
            text=True,
            timeout=8,
        )
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    except Exception:
        pass
    return os.getcwd()


def _normalize_keywords(keywords: Any) -> list[str]:
    if isinstance(keywords, str):
        parts = [p.strip() for p in keywords.split(",")]
    elif isinstance(keywords, (list, tuple)):
        parts = []
        for k in keywords:
            if k is None:
                continue
            parts.append(str(k).strip())
    else:
        parts = [str(keywords).strip()] if keywords is not None else []
    return [p for p in parts if p]


def _git_grep(keyword: str, project_dir: str) -> list[tuple[str, int]]:
    try:
        r = subprocess.run(
            [
                "git", "grep", "-n", "-I", "-F", "-e", keyword,
                "--", ".", ":!tests", ":!plan", ":!node_modules", ":!*.min.js",
            ],
            cwd=project_dir,
            capture_output=True,
            text=True,
            timeout=8,
        )
    except Exception:
        return []
    # git grep returns 1 for no matches, >1 for errors
    if r.returncode not in (0, 1):
        # still parse any output we got
        pass
    hits: list[tuple[str, int]] = []
    for line in r.stdout.splitlines():
        if len(hits) >= 200:
            break
        # format: path:line:content
        m = re.match(r"^([^:]+):(\d+):", line)
        if not m:
            continue
        path = m.group(1)
        try:
            lno = int(m.group(2))
        except Exception:
            continue
        hits.append((path, lno))
    return hits[:200]


def _py_symbols(path: str, project_dir: str, cache: dict) -> list[tuple[str, int, int]]:
    if path in cache:
        return cache[path]
    full = os.path.join(project_dir, path)
    try:
        with open(full, "r", encoding="utf-8", errors="replace") as f:
            src = f.read()
        tree = ast.parse(src)
    except Exception:
        cache[path] = []
        return []
    syms: list[tuple[str, int, int]] = []

    def walk(nodes, parents):
        for node in nodes:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                name = node.name
                start = getattr(node, "lineno", None)
                end = getattr(node, "end_lineno", start)
                if start is not None:
                    syms.append((name, int(start), int(end if end is not None else start)))
                walk(ast.iter_child_nodes(node), parents + [node])
            else:
                walk(ast.iter_child_nodes(node), parents)

    walk(list(ast.iter_child_nodes(tree)), [])
    cache[path] = syms
    return syms


def _js_symbols(path: str, project_dir: str, cache: dict) -> list[tuple[str, int, int]]:
    if path in cache:
        return cache[path]
    full = os.path.join(project_dir, path)
    try:
        with open(full, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
    except Exception:
        cache[path] = []
        return []
    syms: list[tuple[str, int, int]] = []
    for i, line in enumerate(lines, start=1):
        m = _JS_SYM_RE.match(line)
        if not m:
            continue
        name = m.group(1) or m.group(2)
        if name:
            syms.append((name, i, i))
    # fill end lines as next symbol start-1 or last line
    out: list[tuple[str, int, int]] = []
    total = len(lines) if lines else 1
    for idx, (name, start, _) in enumerate(syms):
        if idx + 1 < len(syms):
            end = max(start, syms[idx + 1][1] - 1)
        else:
            end = max(start, total)
        out.append((name, start, end))
    cache[path] = out
    return out


def _enclosing_symbol(path: str, line: int, project_dir: str, py_cache: dict, js_cache: dict) -> tuple[str, int, int]:
    lower = path.lower()
    if lower.endswith(".py"):
        syms = _py_symbols(path, project_dir, py_cache)
        best = None
        for name, start, end in syms:
            if start <= line <= end:
                span = end - start
                if best is None or span < (best[2] - best[1]):
                    best = (name, start, end)
        if best:
            return best
        return (f"L{line}", line, line)
    if lower.endswith(".js") or lower.endswith(".ts") or lower.endswith(".tsx") or lower.endswith(".jsx") or lower.endswith(".mjs"):
        syms = _js_symbols(path, project_dir, js_cache)
        best = None
        for name, start, end in syms:
            if start <= line <= end:
                if best is None or start > best[1]:
                    best = (name, start, end)
        if best:
            return best
        # nearest preceding by start
        prec = None
        for name, start, end in syms:
            if start <= line:
                if prec is None or start > prec[1]:
                    prec = (name, start, end)
        if prec:
            return prec
        return (f"L{line}", line, line)
    return (f"L{line}", line, line)


def t_locate(keywords, project_dir: str = "", limit: int = 20) -> str:
    try:
        kws = _normalize_keywords(keywords)
        if not kws:
            return "No matches."
        if not project_dir:
            project_dir = _default_project_dir()
        project_dir = os.path.abspath(project_dir)
        try:
            limit = int(limit)
        except Exception:
            limit = 20
        if limit <= 0:
            return "No matches."

        # (path, symbol, start, end) -> {kw_hits: {kw: count}, total: count}
        agg: dict[tuple[str, str, int, int], dict[str, int]] = {}
        py_cache: dict[str, list[tuple[str, int, int]]] = {}
        js_cache: dict[str, list[tuple[str, int, int]]] = {}

        for kw in kws:
            hits = _git_grep(kw, project_dir)
            for path, line in hits:
                try:
                    sym_name, start, end = _enclosing_symbol(path, line, project_dir, py_cache, js_cache)
                except Exception:
                    sym_name, start, end = f"L{line}", line, line
                key = (path, sym_name, start, end)
                if key not in agg:
                    agg[key] = {}
                agg[key][kw] = agg[key].get(kw, 0) + 1

        if not agg:
            return "No matches."

        n_keywords = len(kws)
        rows = []
        for (path, sym_name, start, end), kw_hits in agg.items():
            distinct = len(kw_hits)
            total_hits = sum(kw_hits.values())
            score = distinct * 10 + total_hits
            rows.append((score, distinct, total_hits, path, sym_name, start, end))

        rows.sort(key=lambda r: (-r[0], r[3], r[5], r[4]))
        rows = rows[:limit]

        out = []
        for score, distinct, total_hits, path, sym_name, start, end in rows:
            out.append(
                f"{path}:{sym_name}  (L{start}-L{end})  kw={distinct}/{n_keywords} hits={total_hits}"
            )
        out.append('Use these as code=["path:symbol"] packets.')
        return "\n".join(out)
    except Exception:
        return "No matches."
