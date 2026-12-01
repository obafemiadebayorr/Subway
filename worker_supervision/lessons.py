import json
import os
import sys
import time
import hashlib
import threading
from dataclasses import dataclass, field, asdict
from typing import List, Dict, Any, Optional

try:
    import server as _s
except ImportError:
    _s = None

_LOCAL_LOCK = threading.Lock()


def _get_subway_dir() -> str:
    sub_dir = getattr(_s, "SUBWAY_DIR", None) or os.environ.get("SUBWAY_DIR") or os.path.expanduser("~/.subway")
    return str(sub_dir)


def _get_lessons_path() -> str:
    return os.path.join(_get_subway_dir(), "worker_lessons.jsonl")


def _get_lock_path() -> str:
    return os.path.join(_get_subway_dir(), "worker_lessons.lock")


@dataclass
class WorkerLesson:
    task_kind: str
    failure_class: str
    provider: str
    model: str
    files_touched: List[str]
    lesson: str
    recommended_action: Dict[str, Any] = field(default_factory=dict)
    timestamp: float = 0.0
    occurrences: int = 1
    fingerprint: str = ""
    version: int = 1

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "WorkerLesson":
        return cls(
            task_kind=str(data.get("task_kind", "")),
            failure_class=str(data.get("failure_class", "")),
            provider=str(data.get("provider", "")),
            model=str(data.get("model", "")),
            files_touched=list(data.get("files_touched") or []),
            lesson=str(data.get("lesson", "")),
            recommended_action=dict(data.get("recommended_action") or {}),
            timestamp=float(data.get("timestamp", 0.0)),
            occurrences=int(data.get("occurrences", 1)),
            fingerprint=str(data.get("fingerprint", "")),
            version=int(data.get("version", 1)),
        )


def _compute_lesson_fingerprint(task_kind: str, failure_class: str, files_touched: List[str], lesson: str = "") -> str:
    if not files_touched:
        file_anchor = "general"
    else:
        # sorted basenames / normalized paths
        anchors = sorted([os.path.basename(f) or f for f in files_touched if f])
        if not anchors:
            file_anchor = "general"
        else:
            file_anchor = ",".join(anchors)
    return f"{task_kind}:{failure_class}:{file_anchor}"


def _acquire_lock():
    class _LockContext:
        def __init__(self):
            self.file_obj = None

        def __enter__(self):
            _LOCAL_LOCK.acquire()
            lock_dir = _get_subway_dir()
            os.makedirs(lock_dir, exist_ok=True)
            lock_file = _get_lock_path()
            try:
                import fcntl
                self.file_obj = open(lock_file, "a+")
                fcntl.flock(self.file_obj.fileno(), fcntl.LOCK_EX)
            except Exception:
                pass
            return self

        def __exit__(self, exc_type, exc_val, exc_tb):
            try:
                if self.file_obj:
                    import fcntl
                    fcntl.flock(self.file_obj.fileno(), fcntl.LOCK_UN)
                    self.file_obj.close()
            except Exception:
                pass
            finally:
                _LOCAL_LOCK.release()

    return _LockContext()


def load_lessons() -> List[WorkerLesson]:
    path = _get_lessons_path()
    if not os.path.exists(path):
        return []

    lessons = []
    with _acquire_lock():
        try:
            with open(path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        data = json.loads(line)
                        lessons.append(WorkerLesson.from_dict(data))
                    except Exception:
                        continue
        except Exception:
            return []
    return lessons


def _save_lessons_atomic_locked(entries: List[WorkerLesson]) -> None:
    subway_dir = _get_subway_dir()
    os.makedirs(subway_dir, exist_ok=True)
    target_path = _get_lessons_path()
    temp_path = f"{target_path}.tmp.{os.getpid()}.{time.time()}"

    with open(temp_path, "w", encoding="utf-8") as f:
        for entry in entries:
            f.write(json.dumps(entry.to_dict()) + "\n")
        f.flush()
        os.fsync(f.fileno())

    os.replace(temp_path, target_path)


def _prune_lessons_locked(
    entries: List[WorkerLesson],
    max_entries: int = 500,
    max_age_days: int = 14,
    now: Optional[float] = None
) -> List[WorkerLesson]:
    if now is None:
        now = time.time()
    cutoff = now - (max_age_days * 86400.0)

    # Filter out entries older than max_age_days, unless keeping high-frequency rules when still under cap
    # We first collect valid age entries and expired ones
    fresh = []
    expired = []
    for e in entries:
        if e.timestamp >= cutoff:
            fresh.append(e)
        else:
            expired.append(e)

    result = list(fresh)
    # If still under cap, allow expired entries that are high-frequency (occurrences > 1)
    if len(result) < max_entries and expired:
        expired_high_freq = [e for e in expired if e.occurrences > 1]
        expired_high_freq.sort(key=lambda x: (x.occurrences, x.timestamp), reverse=True)
        slots_left = max_entries - len(result)
        result.extend(expired_high_freq[:slots_left])

    # If still > max_entries, sort by (occurrences, timestamp) descending, keep top max_entries
    if len(result) > max_entries:
        result.sort(key=lambda x: (x.occurrences, x.timestamp), reverse=True)
        result = result[:max_entries]

    return result


def record_worker_lesson(
    lesson: WorkerLesson,
    dedupe_window_seconds: float = 86400.0,
    max_entries: int = 500,
    max_age_days: int = 14
) -> WorkerLesson:
    if lesson.timestamp <= 0.0:
        lesson.timestamp = time.time()
    if not lesson.fingerprint:
        lesson.fingerprint = _compute_lesson_fingerprint(
            task_kind=lesson.task_kind,
            failure_class=lesson.failure_class,
            files_touched=lesson.files_touched,
            lesson=lesson.lesson
        )

    with _acquire_lock():
        target_path = _get_lessons_path()
        entries: List[WorkerLesson] = []
        if os.path.exists(target_path):
            try:
                with open(target_path, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            entries.append(WorkerLesson.from_dict(json.loads(line)))
                        except Exception:
                            continue
            except Exception:
                entries = []

        # Check for deduplication
        found_idx = -1
        for idx, existing in enumerate(entries):
            if existing.fingerprint == lesson.fingerprint:
                if abs(lesson.timestamp - existing.timestamp) <= dedupe_window_seconds:
                    found_idx = idx
                    break

        if found_idx >= 0:
            existing = entries[found_idx]
            existing.occurrences += max(1, lesson.occurrences)
            existing.timestamp = lesson.timestamp
            existing.lesson = lesson.lesson
            existing.recommended_action = lesson.recommended_action
            existing.provider = lesson.provider
            existing.model = lesson.model
            # Merge files_touched preserving order
            merged_files = list(existing.files_touched)
            for f in lesson.files_touched:
                if f not in merged_files:
                    merged_files.append(f)
            existing.files_touched = merged_files
            returned_lesson = existing
        else:
            entries.append(lesson)
            returned_lesson = lesson

        if len(entries) > max_entries:
            entries = _prune_lessons_locked(
                entries,
                max_entries=max_entries,
                max_age_days=max_age_days,
                now=lesson.timestamp
            )

        _save_lessons_atomic_locked(entries)
        return returned_lesson


def prune_lessons(max_entries: int = 500, max_age_days: int = 14) -> int:
    with _acquire_lock():
        target_path = _get_lessons_path()
        if not os.path.exists(target_path):
            return 0
        entries = []
        try:
            with open(target_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entries.append(WorkerLesson.from_dict(json.loads(line)))
                    except Exception:
                        continue
        except Exception:
            return 0

        original_count = len(entries)
        pruned = _prune_lessons_locked(entries, max_entries=max_entries, max_age_days=max_age_days)
        removed_count = original_count - len(pruned)
        if removed_count > 0:
            _save_lessons_atomic_locked(pruned)
        return removed_count


def query_relevant_lessons(task_kind: str, file_paths: List[str], limit: int = 3) -> List[WorkerLesson]:
    lessons = load_lessons()
    if not lessons:
        return []

    input_paths = set(file_paths)
    input_basenames = {os.path.basename(p) for p in file_paths if p}

    scored: List[tuple] = []
    for entry in lessons:
        score = 0.0
        # Exact task_kind match bonus
        if entry.task_kind and entry.task_kind == task_kind:
            score += 10.0
        elif task_kind and entry.task_kind in task_kind:
            score += 5.0

        # File overlap bonus
        entry_paths = set(entry.files_touched)
        entry_basenames = {os.path.basename(p) for p in entry.files_touched if p}

        exact_file_matches = len(input_paths.intersection(entry_paths))
        basename_matches = len(input_basenames.intersection(entry_basenames))

        score += (exact_file_matches * 5.0) + (basename_matches * 3.0)
        # Relevance first: a file match or an exact task-kind match (occurrences alone used to qualify).
        if not (exact_file_matches or basename_matches or (task_kind and entry.task_kind == task_kind)):
            continue

        # Occurrences bonus
        score += min(float(entry.occurrences), 10.0) * 1.0

        # Recency bonus (normalize relative to recent hours/days)
        # Small boost for higher timestamp
        score += (entry.timestamp / 1e10)

        if score > 0:
            scored.append((score, entry))

    scored.sort(key=lambda x: x[0], reverse=True)
    return [entry for _, entry in scored[:limit]]
