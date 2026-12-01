import os
import shutil
import subprocess
import sys
import tempfile


def _is_pytest_file(path: str) -> bool:
    if not path.endswith(".py"):
        return False
    base = os.path.basename(path)
    return base.startswith("test_") or base.endswith("_test.py")


def check(repo: str, base: str, branch: str, timeout: int = 120) -> dict:
    try:
        diff_proc = subprocess.run(
            ["git", "-C", repo, "diff", "--name-only", "--diff-filter=M", base, branch],
            capture_output=True,
            text=True,
            check=True,
        )
        changed = [line.strip() for line in diff_proc.stdout.splitlines() if line.strip()]
        files = [f for f in changed if _is_pytest_file(f)]
        if not files:
            return {"ran": False, "reason": "no existing tests changed"}

        tmp = tempfile.mkdtemp(prefix="subway_falsifier_")
        try:
            subprocess.run(
                ["git", "-C", repo, "worktree", "add", "--detach", tmp, branch],
                capture_output=True,
                text=True,
                check=True,
            )
            subprocess.run(
                ["git", "-C", tmp, "checkout", base, "--", *files],
                capture_output=True,
                text=True,
                check=True,
            )
            try:
                proc = subprocess.run(
                    [sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", *files],
                    cwd=tmp,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                )
            except subprocess.TimeoutExpired:
                return {
                    "ran": True,
                    "old_tests_pass": None,
                    "files": files,
                    "tail": "timeout",
                }
            if proc.returncode == 5:  # pytest: no tests collected (a module named test_*.py, e.g. test_guard.py)
                return {"ran": False, "reason": "no tests collected", "files": files}
            combined = (proc.stdout or "") + (proc.stderr or "")
            tail = "\n".join(combined.splitlines()[-20:])
            return {
                "ran": True,
                "old_tests_pass": proc.returncode == 0,
                "files": files,
                "tail": tail,
            }
        finally:
            try:
                subprocess.run(
                    ["git", "-C", repo, "worktree", "remove", "--force", tmp],
                    capture_output=True,
                    text=True,
                )
            except Exception:
                pass
            shutil.rmtree(tmp, ignore_errors=True)
    except Exception as e:
        return {"ran": False, "reason": str(e)}


def summary(res: dict) -> str:
    if not isinstance(res, dict):
        return ""
    if res.get("ran") and res.get("old_tests_pass") is False:
        files = res.get("files") or []
        return "Falsifier: old versions of " + ", ".join(files) + " fail on this change"
    return ""
