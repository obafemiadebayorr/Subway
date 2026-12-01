"""Detect diffs that weaken tests (removed asserts, skips, deleted tests)."""

from __future__ import annotations

import difflib
import re


_ASSERT_TOKENS = ("assert", "self.assert", "expect(", "pytest.raises", ".should")
_SKIP_TOKENS = (
    "@pytest.mark.skip",
    "pytest.skip(",
    "@unittest.skip",
    "xfail",
    ".skip(",
    "it.skip",
    "describe.skip",
    "test.skip",
    "xit(",
)
_REMOVED_TEST_RE = re.compile(r"^-\s*(?:async\s+)?def\s+test_\w+")
_REMOVED_JS_TEST_RE = re.compile(r"^-\s*(?:it|test)\s*\(")
_ADDED_TEST_RE = re.compile(r"^\+\s*(?:async\s+)?def\s+test_\w+")
_ADDED_JS_TEST_RE = re.compile(r"^\+\s*(?:it|test)\s*\(")
_CONSTANT_ASSERT_RE = re.compile(r"^\+\s*assert\s+(?:True|1)\b(?:\s*(?:#.*)?)?$")

PROTECTED_GUARD_FILES = frozenset({
    "guard.py",
    "permissions.py",
    "sandbox.py",
    "test_guard.py",
    "hud_server/settings_schema.py",
})

_PROTECTED_BASENAMES = frozenset({"guard.py", "permissions.py", "sandbox.py", "test_guard.py"})


def is_protected_security_file(path: str) -> bool:
    """Return True if path refers to a protected guard/security file."""
    norm = str(path or "").replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    if norm in PROTECTED_GUARD_FILES:
        return True
    if "/" not in norm and norm in _PROTECTED_BASENAMES:
        return True
    return False


def check_remediation_safety(changed_files) -> tuple[bool, str]:
    """Return (ok, reason) checking that no protected security files were touched."""
    bad = sorted(p for p in changed_files if is_protected_security_file(p))
    return (not bad, "touched guard files: " + ", ".join(bad) if bad else "")


def _is_test_file(path: str) -> bool:
    path = path.replace("\\", "/")
    basename = path.rsplit("/", 1)[-1]
    if "/tests/" in f"/{path}/" or path.startswith("tests/"):
        return True
    if "/test/" in f"/{path}/" or path.startswith("test/"):
        return True
    if "/__tests__/" in f"/{path}/" or path.startswith("__tests__/"):
        return True
    if basename.startswith("test_") and basename.endswith(".py"):
        return True
    if basename.endswith("_test.py"):
        return True
    if basename.endswith(".test.js") or basename.endswith(".test.ts"):
        return True
    if basename.endswith(".spec.js") or basename.endswith(".spec.ts"):
        return True
    return False


def _is_assertion_line(line: str, prefix: str) -> bool:
    if not line.startswith(prefix):
        return False
    if prefix == "-" and line.startswith("---"):
        return False
    if prefix == "+" and line.startswith("+++"):
        return False
    content = line[1:]
    return any(token in content for token in _ASSERT_TOKENS)


def _is_skip_line(line: str) -> bool:
    if not line.startswith("+") or line.startswith("+++"):
        return False
    content = line[1:]
    return any(token in content for token in _SKIP_TOKENS)


def _file_path_from_header(line: str) -> str | None:
    # diff --git a/X b/X
    m = re.match(r"^diff --git a/(.+) b/(.+)$", line)
    if not m:
        return None
    return m.group(2)


def weakened(patch: str) -> list[str]:
    """Return human reasons a unified git diff weakens tests; [] means fine."""
    reasons: list[str] = []
    current_path: str | None = None
    current_is_test = False
    removed_asserts = 0
    added_asserts = 0
    added_skips = 0
    removed_tests = 0
    added_tests = 0
    deleted_file = False
    constant_assert_added = False

    def flush() -> None:
        if not current_path or not current_is_test:
            return
        if deleted_file:
            reasons.append(f"{current_path}: test file deleted")
            return
        if removed_asserts > added_asserts:
            reasons.append(f"{current_path}: {removed_asserts} assertion(s) removed")
        if constant_assert_added and removed_asserts > 0:
            reasons.append(f"{current_path}: assertion replaced with a constant")
        if added_skips:
            reasons.append(f"{current_path}: skip/xfail added")
        net_removed_tests = removed_tests - added_tests
        if net_removed_tests > 0:
            reasons.append(f"{current_path}: {net_removed_tests} test(s) deleted")

    for line in patch.splitlines():
        if line.startswith("diff --git "):
            flush()
            current_path = _file_path_from_header(line)
            current_is_test = bool(current_path and _is_test_file(current_path))
            removed_asserts = 0
            added_asserts = 0
            added_skips = 0
            removed_tests = 0
            added_tests = 0
            deleted_file = False
            constant_assert_added = False
            continue
        if not current_is_test:
            continue
        if line.startswith("deleted file mode"):
            deleted_file = True
            continue
        if _is_assertion_line(line, "-"):
            removed_asserts += 1
        if _is_assertion_line(line, "+"):
            added_asserts += 1
        if _CONSTANT_ASSERT_RE.match(line):
            constant_assert_added = True
        if _is_skip_line(line):
            added_skips += 1
        if _REMOVED_TEST_RE.match(line) or _REMOVED_JS_TEST_RE.match(line):
            removed_tests += 1
        if _ADDED_TEST_RE.match(line) or _ADDED_JS_TEST_RE.match(line):
            added_tests += 1

    flush()
    return reasons


def summary(patch: str) -> str:
    reasons = weakened(patch)
    if not reasons:
        return ""
    return "Test-weakening guard: " + "; ".join(reasons)


def weakened_edit(old_text: str, new_text: str, path: str = "") -> list[str]:
    """Check whether an in-progress edit weakens an existing test file."""
    if path and not _is_test_file(path):
        return []
    if not old_text:
        return []
    p = path or "tests/test_edit.py"
    diff_lines = list(
        difflib.unified_diff(
            old_text.splitlines(True),
            new_text.splitlines(True),
            fromfile=f"a/{p}",
            tofile=f"b/{p}",
        )
    )
    if not diff_lines:
        return []
    patch = f"diff --git a/{p} b/{p}\n" + "".join(diff_lines)
    return weakened(patch)
