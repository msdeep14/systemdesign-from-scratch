"""Static guards catching unrouted sharding ORM calls and unsafe postgres-init scripts."""

import ast
import os
import re
import subprocess
import sys
from pathlib import Path

PHOTOZ_DIR = Path(__file__).resolve().parent.parent
APP_DIRS = ("bses", "users", "photos", "stories", "communities", "notifications", "newsfeed")
SHARDED_MODEL_NAMES = {
    "Photo",
    "Comment",
    "Like",
    "PhotoTag",
    "Story",
    "Notification",
    "UserProfile",
    "UsernameLookup",
    "Follow",
    "FollowByFollowing",
    "Community",
    "CommunityMembership",
    "UserCommunityMembership",
    "CommunityPhotoFeed",
}
SKIP_DIRS = {"migrations", "tests", "__pycache__"}
# Known single-DB rollback branches guarded by `if not use_shard_*:` (tracked as audit H9).
ROLLBACK_ALLOWLIST = {
    "photos/services.py:189",
    "photos/services.py:242",
    "photos/services.py:271",
    "photos/services.py:294",
    "photos/services.py:391",
    "photos/services.py:481",
}


def _chain_root_and_calls(node: ast.AST) -> tuple[str | None, list[str]]:
    calls: list[str] = []
    cur: ast.AST = node
    while True:
        if isinstance(cur, ast.Call):
            if isinstance(cur.func, ast.Attribute):
                calls.append(cur.func.attr)
                cur = cur.func.value
                continue
            return None, calls
        if isinstance(cur, ast.Attribute):
            calls.append(cur.attr)
            cur = cur.value
            continue
        if isinstance(cur, ast.Name):
            return cur.id, calls
        return None, calls


def _check_python_file(path: Path) -> list[str]:
    rel = path.relative_to(PHOTOZ_DIR).as_posix()
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=rel)
    errors: list[str] = []

    if rel != "newsfeed/services.py" and re.search(r"""cache\.delete\(\s*f?["']feed:""", source):
        errors.append(f"{rel}: use invalidate_feed_cache() instead of cache.delete('feed:...')")
    for match in re.finditer(r"\.([a-z_]+)\.using\(", source):
        if match.group(1) != "objects":
            line = source.count("\n", 0, match.start()) + 1
            errors.append(
                f"{rel}:{line}: reverse manager .{match.group(1)}.using() calls router before "
                "using(); query Model.objects.using(...) directly"
            )

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        root, chain = _chain_root_and_calls(node)
        if not root or "objects" not in chain or "using" in chain:
            continue
        if (
            root in {"User", "UserModel"}
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "select_related"
            and any(isinstance(arg, ast.Constant) and arg.value == "profile" for arg in node.args)
        ):
            errors.append(f"{rel}:{node.lineno}: unrouted {root}.objects.select_related('profile')")
        loc = f"{rel}:{node.lineno}"
        if (
            root in SHARDED_MODEL_NAMES
            and isinstance(node.func, ast.Attribute)
            and node.func.attr
            in {
                "filter",
                "get",
                "create",
                "update",
                "delete",
                "count",
                "exists",
                "first",
                "all",
                "only",
                "bulk_create",
                "bulk_update",
                "get_or_create",
                "update_or_create",
            }
            and loc not in ROLLBACK_ALLOWLIST
        ):
            errors.append(f"{loc}: unrouted {root}.objects.{node.func.attr}()")
    return errors


def _check_init_scripts() -> list[str]:
    errors: list[str] = []
    init_dir = PHOTOZ_DIR / "postgres-init"
    if not init_dir.is_dir():
        return errors
    for script in sorted(init_dir.glob("*.sh")):
        rel = script.relative_to(PHOTOZ_DIR).as_posix()
        proc = subprocess.run(
            ["bash", "-n", str(script)], capture_output=True, text=True, check=False
        )
        if proc.returncode != 0:
            errors.append(f"{rel}: bash -n failed: {proc.stderr.strip()}")
        is_exec = os.access(script, os.X_OK)
        text = script.read_text(encoding="utf-8")
        if not is_exec and re.search(r"^\s*exit\b", text, re.MULTILINE):
            errors.append(
                f"{rel}: non-executable initdb script uses 'exit' (sourced by postgres entrypoint)"
            )
    return errors


def main() -> int:
    errors: list[str] = []
    for app in APP_DIRS:
        app_path = PHOTOZ_DIR / app
        if not app_path.is_dir():
            continue
        for py_file in sorted(app_path.rglob("*.py")):
            if any(part in SKIP_DIRS for part in py_file.parts):
                continue
            errors.extend(_check_python_file(py_file))
    errors.extend(_check_init_scripts())

    if errors:
        for err in errors:
            print(f"ERROR: {err}")
        return 1
    print("OK: sharding and postgres-init guards passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
