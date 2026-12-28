#!/usr/bin/env python3
"""Preview, apply, and verify opt-in Antigravity (agy) settings defaults.

Applies only safe defaults that stay inside the reviewed allowlist admitted by
managed `agent-session start --agent agy` launches:

  - `toolPermission`: `"request-review"` (when absent)
  - `permissions.allow`: `[]` (when absent; never adds an allow rule)
  - `useG1Credits`: `false` (when absent; never turns on paid credits)

All existing user keys are preserved. Preview (`--dry-run`) is the default and
prints a unified diff without writing. `--apply` flushes the diff to stdout
before writing atomically with mode `0600`. `--check` verifies that the file
is owner-private (`0600`), has the kit defaults, and stays inside the
managed-session admission contract.
"""

from __future__ import annotations

import argparse
import copy
import difflib
import json
import os
from pathlib import Path
import stat
import sys

SETTINGS_LIMIT = 64 * 1024

REVIEWED_TOP_KEYS = frozenset({
    "$schema",
    "agentMode",
    "toolPermission",
    "permissions",
    "colorScheme",
    "model",
    "statusLine",
    "trustedWorkspaces",
    "useG1Credits",
})
REVIEWED_PERMISSION_KEYS = frozenset({"allow", "ask", "deny"})
REVIEWED_STATUS_LINE_KEYS = frozenset({"type", "command", "enabled"})
REVIEWED_AGENT_MODES = frozenset({"", "plan"})
REVIEWED_TOOL_PERMISSIONS = frozenset({"request-review", "strict", "always-proceed"})


def default_settings_path() -> Path:
    return Path.home() / ".gemini" / "antigravity-cli" / "settings.json"


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _reject_json_constant(token: str) -> object:
    raise ValueError(f"invalid JSON constant: {token}")


def check_path_safety(path: Path) -> None:
    if path.is_absolute():
        parts = path.parts
        current = Path(parts[0])
        rest = parts[1:]
    else:
        current = Path.cwd().resolve()
        rest = path.parts

    for part in rest:
        if part in ("", "."):
            continue
        current = current / part
        if current.is_symlink():
            raise ValueError(f"refusing symlinked path component: {current}")

    if path.exists() and not path.is_file():
        raise ValueError(f"expected a regular settings file: {path}")


def load_settings(path: Path) -> tuple[dict[str, object], str, bool]:
    check_path_safety(path)
    if not path.exists():
        return {}, "", False
    raw = path.read_bytes()
    if len(raw) > SETTINGS_LIMIT:
        raise ValueError(f"settings file exceeds {SETTINGS_LIMIT} bytes: {path}")
    text = raw.decode("utf-8")
    data = json.loads(
        text,
        object_pairs_hook=_reject_duplicate_keys,
        parse_constant=_reject_json_constant,
    )
    if not isinstance(data, dict):
        raise ValueError(f"settings root must be a JSON object: {path}")
    return data, text, True


def apply_defaults(settings: dict[str, object]) -> dict[str, object]:
    merged = copy.deepcopy(settings)
    if "permissions" in merged and not isinstance(merged["permissions"], dict):
        raise ValueError("settings.permissions must be a JSON object")
    if "statusLine" in merged and not isinstance(merged["statusLine"], dict):
        raise ValueError("settings.statusLine must be a JSON object")

    merged.setdefault("toolPermission", "request-review")
    permissions = merged.setdefault("permissions", {})
    assert isinstance(permissions, dict)
    permissions.setdefault("allow", [])
    merged.setdefault("useG1Credits", False)
    return merged


def serialize_settings(settings: dict[str, object]) -> str:
    pretty = json.dumps(settings, indent=2, allow_nan=False) + "\n"
    if len(pretty.encode("utf-8")) <= SETTINGS_LIMIT:
        return pretty
    compact = json.dumps(settings, separators=(",", ":"), allow_nan=False) + "\n"
    if len(compact.encode("utf-8")) <= SETTINGS_LIMIT:
        return compact
    raise ValueError(f"serialized settings exceed {SETTINGS_LIMIT} bytes")


def _is_str_list(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def find_admission_issues(settings: dict[str, object]) -> list[str]:
    """Return reasons a managed agy launch would refuse `settings`."""
    issues: list[str] = []

    unknown_top = sorted(set(settings) - REVIEWED_TOP_KEYS)
    if unknown_top:
        issues.append(f"unreviewed top-level keys: {', '.join(unknown_top)}")

    if "$schema" in settings and not isinstance(settings["$schema"], str):
        issues.append("$schema must be a string")

    if "agentMode" in settings:
        mode = settings["agentMode"]
        if not isinstance(mode, str) or mode not in REVIEWED_AGENT_MODES:
            issues.append(f"agentMode={mode!r} is not admitted (expected '' or 'plan')")

    if "toolPermission" in settings:
        tp = settings["toolPermission"]
        if not isinstance(tp, str) or tp not in REVIEWED_TOOL_PERMISSIONS:
            issues.append(
                f"toolPermission={tp!r} is not admitted "
                "(expected 'request-review', 'strict', or 'always-proceed')"
            )

    if "permissions" in settings:
        perms = settings["permissions"]
        if not isinstance(perms, dict):
            issues.append("permissions must be a JSON object")
        else:
            unknown_perms = sorted(set(perms) - REVIEWED_PERMISSION_KEYS)
            if unknown_perms:
                issues.append(f"unreviewed permissions keys: {', '.join(unknown_perms)}")
            for key in ("allow", "ask", "deny"):
                if key in perms and not _is_str_list(perms[key]):
                    issues.append(f"permissions.{key} must be an array of strings")
            if isinstance(perms.get("allow"), list) and len(perms["allow"]) > 0:
                issues.append("permissions.allow must be empty for managed agy sessions")

    if "colorScheme" in settings and not isinstance(settings["colorScheme"], str):
        issues.append("colorScheme must be a string")

    if "model" in settings and not isinstance(settings["model"], str):
        issues.append("model must be a string")

    if "statusLine" in settings:
        sl = settings["statusLine"]
        if not isinstance(sl, dict):
            issues.append("statusLine must be a JSON object")
        else:
            unknown_sl = sorted(set(sl) - REVIEWED_STATUS_LINE_KEYS)
            if unknown_sl:
                issues.append(f"unreviewed statusLine keys: {', '.join(unknown_sl)}")
            if "type" in sl and not isinstance(sl["type"], str):
                issues.append("statusLine.type must be a string")
            if "command" in sl:
                if not isinstance(sl["command"], str):
                    issues.append("statusLine.command must be a string")
                elif sl["command"] != "":
                    issues.append("statusLine.command must be empty for managed agy sessions")
            if "enabled" in sl and not isinstance(sl["enabled"], bool):
                issues.append("statusLine.enabled must be a boolean")

    if "trustedWorkspaces" in settings and not _is_str_list(settings["trustedWorkspaces"]):
        issues.append("trustedWorkspaces must be an array of strings")

    if "useG1Credits" in settings:
        credits = settings["useG1Credits"]
        if not isinstance(credits, bool) or credits is not False:
            issues.append("useG1Credits must be false for managed agy sessions")

    return issues


def format_diff(path: Path, before_text: str, after_text: str, existed: bool) -> str:
    from_label = str(path) if existed else f"{path} (absent)"
    diff = difflib.unified_diff(
        before_text.splitlines(keepends=True),
        after_text.splitlines(keepends=True),
        fromfile=from_label,
        tofile=str(path),
    )
    return "".join(diff)


def ensure_private_parents(path: Path) -> None:
    check_path_safety(path)
    parent = path.parent
    if parent.name == "antigravity-cli" and parent.parent.name == ".gemini":
        gemini = parent.parent
        if not gemini.exists():
            gemini.mkdir(mode=0o700, parents=True)
            os.chmod(gemini, 0o700)
    if not parent.exists():
        parent.mkdir(mode=0o700, parents=True)
        os.chmod(parent, 0o700)


def write_atomic(path: Path, content: str) -> None:
    check_path_safety(path)
    ensure_private_parents(path)
    mode = 0o600
    tmp_path = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    data = content.encode("utf-8")
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists() or tmp_path.is_symlink():
            tmp_path.unlink()


def run_check(path: Path) -> int:
    settings, _text, existed = load_settings(path)
    if not existed:
        print(f"missing agy settings file: {path}", file=sys.stderr)
        return 1

    issues = find_admission_issues(settings)
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode & 0o077 != 0:
        issues.append(f"settings file mode {oct(mode)} is not owner-private (expected 0o600)")
    if "toolPermission" not in settings:
        issues.append("missing kit default: toolPermission")
    perms = settings.get("permissions")
    if not isinstance(perms, dict) or "allow" not in perms:
        issues.append("missing kit default: permissions.allow")
    if "useG1Credits" not in settings:
        issues.append("missing kit default: useG1Credits")

    if issues:
        for issue in issues:
            print(f"agy settings check failed: {issue}", file=sys.stderr)
        return 1

    print(f"OK: {path}")
    return 0


def run_sync(path: Path, *, apply: bool) -> int:
    before, before_text, existed = load_settings(path)
    after = apply_defaults(before)
    after_text = serialize_settings(after)

    for issue in find_admission_issues(after):
        print(f"warning: managed agy sessions refuse this setting: {issue}", file=sys.stderr)

    existing_mode = stat.S_IMODE(path.stat().st_mode) if existed else 0o600
    mode_unsafe = existed and (existing_mode & 0o077 != 0)
    content_changed = (not existed) or (after != before)
    if not content_changed and not mode_unsafe:
        print(f"No changes needed for {path}")
        return 0

    if content_changed:
        diff_text = format_diff(path, before_text, after_text, existed)
        sys.stdout.write(diff_text)
    if mode_unsafe:
        sys.stdout.write(f"Mode change: {oct(existing_mode)} -> 0o600 for {path}\n")
    sys.stdout.flush()

    if not apply:
        print("Dry run: no files written.")
        sys.stdout.flush()
        return 0

    write_atomic(path, after_text if content_changed else before_text)
    print(f"Updated {path}")
    sys.stdout.flush()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--settings-path",
        type=Path,
        default=None,
        help="Target agy settings.json path (default: ~/.gemini/antigravity-cli/settings.json)",
    )
    action = parser.add_mutually_exclusive_group()
    action.add_argument(
        "--dry-run",
        action="store_true",
        help="Show the unified diff without writing (default)",
    )
    action.add_argument(
        "--apply",
        action="store_true",
        help="Show the unified diff and write the merged settings file",
    )
    action.add_argument(
        "--check",
        action="store_true",
        help="Verify that the settings file has the kit defaults and passes managed-session checks",
    )
    args = parser.parse_args(argv)
    path = (args.settings_path or default_settings_path()).expanduser()

    try:
        if args.check:
            return run_check(path)
        return run_sync(path, apply=args.apply)
    except (OSError, ValueError) as exc:
        print(f"agy-settings: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
