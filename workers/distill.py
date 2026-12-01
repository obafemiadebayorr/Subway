"""Distill a completed worker run into a reusable skill."""
from __future__ import annotations

import os
import re
import subprocess
from typing import Any, Dict, List


def _slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    s = re.sub(r"-{2,}", "-", s)
    return s[:60].strip("-") or "worker"


def _tail_text(path: str, max_chars: int = 4000) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            data = f.read()
    except OSError:
        return ""
    if len(data) <= max_chars:
        return data
    return data[-max_chars:]


def extract(worker_id: str) -> Dict[str, Any]:
    """Read a worker record and return distillation inputs."""
    import server as _s

    rec = _s._load_worker(worker_id) or {}
    spin = rec.get("spin_args") if isinstance(rec.get("spin_args"), dict) else {}
    brief = spin.get("prompt") or rec.get("prompt") or ""
    role = rec.get("role") or spin.get("role") or ""
    unit = rec.get("unit") if isinstance(rec.get("unit"), dict) else {}
    verify = rec.get("verify") or spin.get("verify") or unit.get("verify") or ""
    status = rec.get("status") or ""
    files_changed = rec.get("files_changed") or []
    if not isinstance(files_changed, list):
        files_changed = []
    if not files_changed and rec.get("repo") and (rec.get("merge_commit") or (rec.get("base") and rec.get("branch_name"))):
        # A merge commit's own changes are against its first parent; base..merge would also
        # count everything else that landed on main since the worker started.
        try:
            cp = subprocess.run(
                ["git", "-C", str(rec["repo"]), "diff", "--name-only", (f"{rec['merge_commit']}^1..{rec['merge_commit']}" if rec.get("merge_commit") else f"{rec['base']}...{rec['branch_name']}")],
                capture_output=True, text=True, timeout=10,
            )
            if cp.returncode == 0:
                files_changed = [ln for ln in cp.stdout.splitlines() if ln.strip()]
        except Exception:
            files_changed = []
    log_path = rec.get("log_file") or os.path.join(_s.WORKERS_DIR, worker_id + ".log")
    log_tail = _tail_text(str(log_path), 4000)
    report = str(rec.get("report") or "")[:1500]
    return {
        "worker_id": worker_id,
        "brief": str(brief),
        "role": str(role),
        "verify": str(verify),
        "status": str(status),
        "files_changed": [str(x) for x in files_changed],
        "log_tail": log_tail,
        "report": report,
    }


def _is_diff_or_content(line: str) -> bool:
    s = line.rstrip("\n")
    if "diff --git" in s:
        return True
    if s.startswith("+++ ") or s.startswith("--- ") or s.startswith("@@ "):
        return True
    if s.startswith("index ") and ".." in s:
        return True
    return False


def _sanitize_lines(text: str) -> List[str]:
    out = []
    in_diff = False
    for raw in (text or "").splitlines():
        if "diff --git" in raw:
            in_diff = True
            continue
        if in_diff:
            # end diff hunk on obvious log boundaries; keep simple
            if raw.startswith("=== ") or raw.startswith("--- worker") or raw.startswith("["):
                in_diff = False
            else:
                continue
        if _is_diff_or_content(raw):
            continue
        out.append(raw)
    return out


def _extract_steps(lines: List[str], limit: int = 8) -> List[str]:
    steps: List[str] = []
    seen = set()
    tool_pat = re.compile(
        r"\b(read|edit|write|bash|grep|find|ls|pytest|python|git|rg|sed|cat|apply_patch|task_add|task_update)\b",
        re.I,
    )
    for line in lines:
        s = line.strip()
        if not s or len(s) > 220:
            continue
        if not tool_pat.search(s):
            continue
        # Prefer lines that look like tool/action logs
        if not any(tok in s.lower() for tok in ("tool", "run", "edit", "read", "write", "bash", "pytest", "command", "$ ")):
            # allow direct command-like lines
            if not s.startswith("$") and not s.startswith("python") and not s.startswith("git "):
                continue
        clean = re.sub(r"\s+", " ", s).strip("-* ")
        clean = clean[:160]
        key = clean.lower()
        if not clean or key in seen:
            continue
        seen.add(key)
        steps.append(clean)
        if len(steps) >= limit:
            break
    if not steps:
        steps = ["Inspect the target files and plan the smallest change.", "Apply edits and run verification."]
    return steps


def _extract_pitfalls(lines: List[str], limit: int = 6) -> List[str]:
    pitfalls: List[str] = []
    seen = set()
    bad_pat = re.compile(r"(error|traceback|exception|failed|failure|stalled|timeout|timed out|denied|not found)", re.I)
    for line in lines:
        s = line.strip()
        if not s or len(s) > 220:
            continue
        if not bad_pat.search(s):
            continue
        clean = re.sub(r"\s+", " ", s).strip("-* ")
        clean = clean[:160]
        key = clean.lower()
        if key in seen:
            continue
        seen.add(key)
        pitfalls.append(clean)
        if len(pitfalls) >= limit:
            break
    if not pitfalls:
        pitfalls = ["Avoid large-file whole reads; grep/read ranges and keep edits targeted."]
    return pitfalls


def _distill_name(role: str, name: str = "") -> str:
    if name:
        n = _slug(name)
        if not n.startswith("distilled-"):
            n = "distilled-" + n
        return n or "distilled-worker"
    cleaned = re.sub(r"^\s*Unit\s+\d+\s*:\s*", "", str(role or ""), flags=re.I)
    words = re.findall(r"[A-Za-z0-9]+", cleaned)[:5]
    base = "-".join(words).lower()
    return "distilled-" + (_slug(base) or _slug(role) or "worker")


def draft_skill(extracted: Dict[str, Any], name: str = "") -> str:
    """Build a SKILL.md text without calling any model."""
    role = str(extracted.get("role") or "worker")
    skill_name = _distill_name(role, name=name)
    brief = str(extracted.get("brief") or "").strip()
    verify = str(extracted.get("verify") or "").strip()
    status = str(extracted.get("status") or "").strip()
    files_changed = extracted.get("files_changed") or []
    log_tail = str(extracted.get("log_tail") or "")
    report = str(extracted.get("report") or "")
    lines = _sanitize_lines(log_tail)

    steps = _extract_steps(lines)
    pitfalls = _extract_pitfalls(lines)

    desc = f"Distilled from {role} worker run ({status or 'unknown status'})."
    desc = desc.replace("\n", " ").strip()

    brief_line = re.sub(r"\s+", " ", brief)[:200] if brief else "No brief captured."
    files_line = ", ".join(str(f) for f in files_changed[:12]) if files_changed else "(none recorded)"

    checkpoints = []
    if verify:
        checkpoints.append(f"Run verify command: `{verify}`")
    checkpoints.append("Confirm changed files match the task scope.")
    if files_changed:
        checkpoints.append(f"Expected touched files include: {files_line}")

    out = []
    out.append("---")
    out.append(f"name: {skill_name}")
    out.append(f"description: {desc}")
    out.append("---")
    out.append(f"# {skill_name}")
    out.append("")
    out.append("## Context")
    out.append(f"- Role: {role}")
    out.append(f"- Status: {status or 'unknown'}")
    out.append(f"- Brief: {brief_line}")
    out.append(f"- Files changed: {files_line}")
    out.append("")
    out.append("## Steps")
    for s in steps:
        out.append(f"- {s}")
    out.append("")
    out.append("## Pitfalls")
    for p in pitfalls:
        out.append(f"- {p}")
    out.append("")
    out.append("## Checkpoints")
    for c in checkpoints:
        out.append(f"- {c}")
    if report.strip():
        report_text = "\n".join(_sanitize_lines(report))[:600].strip()
        if report_text:
            out.append("")
            out.append("## Outcome")
            out.append(report_text)
    out.append("")
    text = "\n".join(out)
    # Absolute safety: never emit diff markers.
    text = text.replace("diff --git", "diff (omitted)")
    return text


def _parse_name(text: str) -> str:
    m = re.search(r"^name:\s*(.+)$", text or "", re.M)
    if m:
        return m.group(1).strip().strip('"').strip("'")
    return "distilled-skill"


def save_skill(text: str, root: str = "") -> str:
    """Write skill text into the distilled skills root and record use."""
    name = _parse_name(text)
    base = root or os.path.join(os.path.expanduser("~"), ".subway-context", "skills-distilled")
    skill_dir = os.path.join(base, name)
    os.makedirs(skill_dir, exist_ok=True)
    path = os.path.join(skill_dir, "SKILL.md")
    with open(path, "w", encoding="utf-8") as f:
        f.write(text if text.endswith("\n") else text + "\n")
    try:
        import skills
        skills.record_use(name, "distill")
    except Exception:
        pass
    return path


def trial_plan(skill_path: str, provider: str, model: str, prompt: str, verify: str, n: int = 3) -> List[Dict[str, Any]]:
    """Return n spin_worker kwargs dicts; does not launch workers."""
    import skills

    # Derive name from file frontmatter when possible.
    name = os.path.basename(os.path.dirname(skill_path)) or "distilled-skill"
    try:
        with open(skill_path, "r", encoding="utf-8", errors="replace") as f:
            head = f.read(4000)
        nm = _parse_name(head)
        if nm:
            name = nm
    except OSError:
        pass

    entry = {
        "name": name,
        "path": skill_path,
        "line": "distilled",
        "version": "?",
        "scripts": [],
    }
    block = skills.borrow_block(entry)
    full_prompt = block + "\n\n" + (prompt or "")
    if str(verify or "").strip():
        full_prompt += "\n\nFinish by running: " + str(verify).strip()
    plans: List[Dict[str, Any]] = []
    for k in range(1, int(n) + 1):
        plans.append({
            "role": f"Distill trial {k}",
            "isolate": True,
            "prompt": full_prompt,
            "provider": provider,
            "model": model,
            "max_tokens": 200000,
            "max_seconds": 900,
        })
    return plans


def _emit_report_manifest(entity_id, kind, worker_ids, summary, files_changed=None, tests_passed=None, thread_id="main"):
    """Best-effort append of a report entry to the manifest. Never raises."""
    try:
        from manifest.envelope import make_envelope
        from manifest.store import append_event
        block = {
            "type": "report",
            "entity_id": str(entity_id),
            "kind": str(kind),
            "worker_ids": list(worker_ids or []),
            "summary": str(summary or "")[:500],
            "files_changed": list(files_changed or []),
            "tests_passed": tests_passed,
        }
        tid = str(thread_id or "main")
        ev = make_envelope(thread=tid, provider="subway", origin="subway", role="subway", block=block)
        append_event(tid, ev)
    except Exception:
        pass


def t_distill_worker(worker_id: str, name: str = "", save: bool = False, root: str = "") -> str:
    try:
        ex = extract(worker_id)
        text = draft_skill(ex, name=name)
        if save:
            path = save_skill(text, root=root)
            result = f"Saved {path}\n" + text
            _emit_report_manifest(worker_id, "distill_worker", [worker_id], result)
            return result
        _emit_report_manifest(worker_id, "distill_worker", [worker_id], text)
        return text
    except Exception as e:
        return f"Error: {e}"
