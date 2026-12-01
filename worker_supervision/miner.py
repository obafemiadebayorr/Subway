"""Mine past runs to extract lessons and tune workflow patterns for token efficiency (T19 Item 6).

Implements run lesson extraction (budget stops, timeouts, falsifier/test regressions,
read guard hits, extreme burn, failures) into worker_lessons.jsonl, and offline/online
mining of past worker runs to tune max_tokens, max_tool_calls, and effort defaults
per workflow pattern.
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import statistics
import time
from typing import Any, Dict, List, Optional


def _pat_name(v: Any) -> str:
    """workflow_pattern is a dict {name, reason, applied} on new workers, a plain name on old ones."""
    return str((v.get("name") if isinstance(v, dict) else v) or "")

try:
    import server as _s
except ImportError:
    _s = None


def _get_subway_dir() -> str:
    sub_dir = getattr(_s, "SUBWAY_DIR", None) or os.environ.get("SUBWAY_DIR") or os.path.expanduser("~/.subway")
    return str(sub_dir)


def _write_json_atomic(path: str, data: Any) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    temp_path = f"{path}.tmp.{os.getpid()}.{time.time()}"
    with open(temp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(temp_path, path)


def extract_lesson_from_run(meta: Dict[str, Any], result: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Detect actionable failure or token-efficiency lessons from a finished run.

    Records the lesson in worker_lessons.jsonl via worker_supervision.lessons.record_worker_lesson
    and returns the recorded lesson dict, or None for normal efficient runs.
    Never raises.
    """
    try:
        if not isinstance(meta, dict):
            meta = {}
        if not isinstance(result, dict):
            result = {}

        # Extract file touched references
        raw_files = (
            meta.get("allowed_files")
            or meta.get("files")
            or result.get("files_changed")
            or result.get("files")
            or []
        )
        if isinstance(raw_files, (list, tuple, set)):
            files = [str(f) for f in raw_files if f and isinstance(f, (str, bytes))]
        elif isinstance(raw_files, str) and raw_files:
            files = [raw_files]
        else:
            files = []

        wid = str(meta.get("id") or result.get("id") or "")
        provider = str(meta.get("provider") or result.get("provider") or "")
        model = str(meta.get("model") or result.get("model") or "")
        prompt = str(meta.get("prompt") or "")
        role = str(meta.get("role") or "").lower()
        task_kind = str(_pat_name(meta.get("workflow_pattern")) or meta.get("task_kind") or meta.get("skill") or "coding")

        status = str(result.get("status") or meta.get("status") or "").lower()
        exit_code = result.get("exit_code")
        error_text = str(result.get("error") or result.get("reason") or meta.get("reason") or "").strip()

        # Token calculation
        tokens = 0
        usage = result.get("usage") or meta.get("usage")
        if isinstance(usage, dict):
            with contextlib.suppress(Exception):
                tokens = int(usage.get("input", 0) + usage.get("output", 0) + usage.get("thinking", 0))
        if tokens == 0:
            raw_tokens = (
                meta.get("tokens_used")
                or result.get("tokens_used")
                or meta.get("tokens")
                or result.get("tokens")
            )
            if raw_tokens is not None:
                with contextlib.suppress(Exception):
                    tokens = int(raw_tokens)

        failure_class = ""
        lesson_text = ""
        recommended_action: Dict[str, Any] = {"source_worker_id": wid}

        # 1. Budget stopped
        if status == "budget_stopped" or result.get("budget_stopped") or meta.get("budget_stopped"):
            failure_class = "budget_stopped"
            lesson_text = f"Worker reached token budget cap ({tokens:,} tokens used). Provide tighter code packets or increase max_tokens."
            recommended_action.update({
                "action": "tighten_scope_or_increase_cap",
                "tokens": tokens,
                "suggested_cap": int(max(tokens * 1.4, 300000)),
            })

        # 2. Timed out / stalled
        elif status in ("timed_out", "timeout", "stalled") or result.get("timed_out") or meta.get("timed_out"):
            failure_class = "timed_out"
            lesson_text = "Worker timed out or stalled. Break work into smaller independent subtasks."
            recommended_action.update({"action": "decompose_subtasks"})

        # 3. Falsifier / test weakening / test guard regression
        elif (
            result.get("falsifier_failed")
            or result.get("test_guard_failed")
            or meta.get("falsifier_failed")
            or meta.get("test_guard_failed")
            or "test_guard" in error_text.lower()
            or "falsifier" in error_text.lower()
        ):
            failure_class = "test_guard_failed"
            lesson_text = "Test weakening or falsifier regression detected. Do not modify, weaken, or stub existing tests."
            recommended_action.update({
                "action": "preserve_tests",
                "error": error_text[:120] if error_text else "test_guard_triggered",
            })

        # 4. Read guard hit
        elif (
            result.get("read_guard_hit")
            or meta.get("read_guard_hit")
            or "read_guard" in error_text.lower()
        ):
            failure_class = "read_guard_hit"
            lesson_text = "Read guard hit. Never read files over 400 lines whole; use read_symbol or line ranges."
            recommended_action.update({"action": "use_read_symbol"})

        # 5. Extreme token burn on simple task
        elif (
            tokens > 350000
            and (
                task_kind == "quick_fix"
                or _pat_name(meta.get("workflow_pattern")) == "quick_fix"
                or role in ("quick_fix", "simple")
                or any(k in prompt.lower() for k in ["typo", "small fix", "rename", "one-line"])
            )
        ):
            failure_class = "extreme_burn"
            lesson_text = f"Extreme token burn ({tokens:,} tokens) on small/quick_fix task. Scope tightly to avoid burning tokens on simple edits."
            recommended_action.update({"action": "cap_tokens", "observed_tokens": tokens})

        # 6. Generic failure with error
        elif (
            status in ("failed", "error")
            or (exit_code is not None and exit_code != 0)
            or (error_text and status != "completed")
        ):
            failure_class = "task_failed"
            summary = error_text[:120] if error_text else "Worker process exited with failure"
            lesson_text = f"Worker failed: {summary}"
            recommended_action.update({"action": "inspect_failure", "error": summary})

        # No lesson to extract for clean, successful, bounded runs
        if not failure_class:
            return None

        from worker_supervision.lessons import WorkerLesson, record_worker_lesson

        lesson = WorkerLesson(
            task_kind=task_kind,
            failure_class=failure_class,
            provider=provider,
            model=model,
            files_touched=files,
            lesson=lesson_text,
            recommended_action=recommended_action,
            timestamp=time.time(),
        )
        recorded = record_worker_lesson(lesson)
        res = recorded.to_dict()
        res["source_worker_id"] = wid
        return res

    except Exception:
        return None


def mine_past_runs(
    workers: Optional[List[Dict[str, Any]]] = None,
    min_samples: int = 2,
    out_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Mine past worker runs to compute token-efficiency recommendations per pattern.

    Groups runs by pattern, calculates success rates, budget stop rates, median and p75 tokens,
    and derives tuned max_tokens, max_tool_calls, and effort settings.
    Atomically writes pattern_tuning.json and returns the result dictionary.
    """
    if workers is None:
        try:
            from workers.outcomes import _all_workers
            workers = _all_workers(include_archive=True)
        except Exception:
            workers = []

    from workers.patterns import WORKFLOW_PATTERNS, route_workflow_pattern

    pattern_runs: Dict[str, List[Dict[str, Any]]] = {}

    for w in workers or []:
        if not isinstance(w, dict):
            continue
        meta = w.get("meta") if isinstance(w.get("meta"), dict) else w
        res = w.get("result") if isinstance(w.get("result"), dict) else w

        pat_name = _pat_name(meta.get("workflow_pattern")) or _pat_name(w.get("workflow_pattern"))
        if not pat_name or pat_name not in WORKFLOW_PATTERNS:
            try:
                routed = route_workflow_pattern(
                    prompt=meta.get("prompt") or w.get("prompt", ""),
                    role=meta.get("role") or w.get("role", ""),
                    tuning={},
                )
                pat_name = routed["name"]
            except Exception:
                pat_name = "feature_build"

        pattern_runs.setdefault(pat_name, []).append({"meta": meta, "result": res, "worker": w})

    tuning_data: Dict[str, Any] = {
        "version": 1,
        "updated_at": time.time(),
        "patterns": {},
    }

    for pat_name, runs in pattern_runs.items():
        if len(runs) < min_samples:
            continue

        base_pat = WORKFLOW_PATTERNS.get(pat_name, WORKFLOW_PATTERNS["feature_build"])
        samples = len(runs)
        success_count = 0
        budget_stop_count = 0
        tokens_list: List[int] = []
        tool_calls_list: List[int] = []

        for item in runs:
            meta = item["meta"]
            res = item["result"]
            w = item["worker"]

            status = str(res.get("status") or meta.get("status") or w.get("status") or "").lower()
            outcome = str(res.get("outcome") or meta.get("outcome") or w.get("outcome") or "").lower()
            exit_code = res.get("exit_code")

            # Check success
            is_success = (
                (status == "completed" or outcome in ("landed", "success"))
                and status not in ("failed", "error", "budget_stopped", "timed_out", "timeout", "rejected")
                and (exit_code is None or exit_code == 0)
            )
            if is_success:
                success_count += 1

            # Check budget stop
            if (
                status == "budget_stopped"
                or res.get("budget_stopped")
                or meta.get("budget_stopped")
                or w.get("budget_stopped")
            ):
                budget_stop_count += 1

            # Tokens
            t = None
            usage = res.get("usage") or meta.get("usage") or w.get("usage")
            if isinstance(usage, dict):
                with contextlib.suppress(Exception):
                    t = int(usage.get("input", 0) + usage.get("output", 0) + usage.get("thinking", 0))
            if not t:
                raw_t = (
                    meta.get("tokens_used")
                    or res.get("tokens_used")
                    or w.get("tokens_used")
                    or meta.get("tokens")
                    or res.get("tokens")
                    or w.get("tokens")
                )
                if raw_t is not None:
                    with contextlib.suppress(Exception):
                        t = int(raw_t)
            if t is not None and t > 0:
                tokens_list.append(t)

            # Tool calls
            tc = (
                res.get("tool_calls")
                or meta.get("tool_calls")
                or w.get("tool_calls")
                or res.get("total_tool_calls")
                or meta.get("total_tool_calls")
            )
            if tc is not None:
                with contextlib.suppress(Exception):
                    tool_calls_list.append(int(tc))

        success_rate = round(success_count / samples, 3)
        budget_stop_rate = round(budget_stop_count / samples, 3)

        if tokens_list:
            sorted_tokens = sorted(tokens_list)
            median_tokens = int(statistics.median(sorted_tokens))
            k = (len(sorted_tokens) - 1) * 0.75
            f = math.floor(k)
            c = math.ceil(k)
            if f == c:
                p75_tokens = int(sorted_tokens[int(k)])
            else:
                p75_tokens = int(round(sorted_tokens[int(f)] * (c - k) + sorted_tokens[int(c)] * (k - f)))
        else:
            median_tokens = int(base_pat["max_tokens"] // 2)
            p75_tokens = int(base_pat["max_tokens"])

        avg_tool_calls = round(sum(tool_calls_list) / len(tool_calls_list), 1) if tool_calls_list else float(base_pat["max_tool_calls"])

        # Tune recommendations according to exact formula
        if budget_stop_rate >= 0.25:
            rec_max_tokens = min(900000, int(max(p75_tokens * 1.4, 300000)))
            rec_tool_calls = min(120, max(20, int(avg_tool_calls * 1.4) if avg_tool_calls > 0 else 50))
            rec_effort = base_pat["effort"]
        elif success_rate >= 0.7 and p75_tokens > 0:
            rec_max_tokens = max(120000, int(p75_tokens * 1.35))
            rec_tool_calls = min(120, max(20, int(avg_tool_calls * 1.3) if avg_tool_calls > 0 else int(base_pat["max_tool_calls"])))
            rec_effort = "low" if median_tokens < 120000 else base_pat["effort"]
        else:
            rec_max_tokens = int(base_pat["max_tokens"])
            rec_tool_calls = int(base_pat["max_tool_calls"])
            rec_effort = base_pat["effort"]

        tuning_data["patterns"][pat_name] = {
            "samples": samples,
            "success_rate": success_rate,
            "budget_stop_rate": budget_stop_rate,
            "median_tokens": median_tokens,
            "p75_tokens": p75_tokens,
            "avg_tool_calls": avg_tool_calls,
            "max_tokens": rec_max_tokens,
            "max_tool_calls": rec_tool_calls,
            "effort": rec_effort,
            "recommended_max_tokens": rec_max_tokens,
            "recommended_max_tool_calls": rec_tool_calls,
            "recommended_effort": rec_effort,
        }

    target_path = out_path or os.path.join(_get_subway_dir(), "pattern_tuning.json")
    try:
        _write_json_atomic(target_path, tuning_data)
    except Exception:
        pass

    return tuning_data


def load_pattern_tuning(path: Optional[str] = None) -> Dict[str, Any]:
    """Read cached pattern_tuning.json, returning {} on missing or invalid file."""
    target_path = path or os.path.join(_get_subway_dir(), "pattern_tuning.json")
    if not os.path.exists(target_path):
        return {}
    try:
        with open(target_path, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def tune_pattern_defaults(
    pattern_cfg: Dict[str, Any],
    tuning: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Return a copy of pattern_cfg updated with mined recommendations."""
    cfg = dict(pattern_cfg)
    pat_name = cfg.get("name", "")
    if tuning is None:
        tuning = load_pattern_tuning()

    patterns_map = tuning.get("patterns", tuning) if isinstance(tuning, dict) else {}
    tuning_entry = patterns_map.get(pat_name) if isinstance(patterns_map, dict) else None

    if tuning_entry and isinstance(tuning_entry, dict):
        if "max_tokens" in tuning_entry:
            cfg["max_tokens"] = tuning_entry["max_tokens"]
        elif "recommended_max_tokens" in tuning_entry:
            cfg["max_tokens"] = tuning_entry["recommended_max_tokens"]

        if "max_tool_calls" in tuning_entry:
            cfg["max_tool_calls"] = tuning_entry["max_tool_calls"]
        elif "recommended_max_tool_calls" in tuning_entry:
            cfg["max_tool_calls"] = tuning_entry["recommended_max_tool_calls"]

        if "effort" in tuning_entry:
            cfg["effort"] = tuning_entry["effort"]
        elif "recommended_effort" in tuning_entry:
            cfg["effort"] = tuning_entry["recommended_effort"]

        cfg["tuned"] = True
    else:
        cfg["tuned"] = cfg.get("tuned", False)

    return cfg
