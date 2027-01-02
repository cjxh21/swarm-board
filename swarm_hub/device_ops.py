"""Cross-platform local development operations with strict allowed_roots enforcement."""

from __future__ import annotations

import base64
import difflib
import fnmatch
import hashlib
import os
import re
import signal
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Iterable

from .security import (
    SENSITIVE_PATH_COMPONENTS,
    PathEscapeError,
    normalize_roots,
    resolve_scoped_path,
)

DEFAULT_MAX_LINES = 2000
DEFAULT_MAX_BYTES = 51200  # 50 KB

DEFAULT_CAPABILITIES: list[str] = [
    "read_file",
    "write_file",
    "apply_patch",
    "list_directory",
    "search_files",
    "run_command",
    "git_read",
    "git_exec",
]

SKIP_DIRS = frozenset({".git", "__pycache__", "node_modules", ".venv", "venv", ".pytest_cache"})

GIT_READ_ACTIONS = frozenset(
    {
        "status",
        "log",
        "diff",
        "show",
        "rev-parse",
        "ls-files",
        "grep",
        "blame",
        "branch",
        "branches",
        "remotes",
        "tags",
        "stash_list",
    }
)

GIT_EXEC_ACTIONS = frozenset(
    {
        "add",
        "commit",
        "switch",
        "checkout",
        "fetch",
        "pull",
        "push",
        "merge",
        "branch",
        "stash",
        "restore",
        "tag",
        "reset",
    }
)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _truncate_head_bytes(text: str, max_bytes: int) -> tuple[str, bool, int, int]:
    raw = text.encode("utf-8")
    total_bytes = len(raw)
    if total_bytes <= max_bytes:
        return text, False, total_bytes, total_bytes
    clipped = raw[:max_bytes].decode("utf-8", errors="ignore")
    kept_bytes = len(clipped.encode("utf-8"))
    return clipped, True, kept_bytes, total_bytes


def _truncate_tail_lines_bytes(
    text: str,
    max_lines: int = DEFAULT_MAX_LINES,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> tuple[str, bool, int, int, int, int]:
    total_bytes = len(text.encode("utf-8"))
    lines = text.splitlines(keepends=True)
    total_lines = len(lines)
    if total_lines <= max_lines and total_bytes <= max_bytes:
        return text, False, total_lines, total_lines, total_bytes, total_bytes

    kept: list[str] = []
    kept_bytes = 0
    for line in reversed(lines):
        line_bytes = len(line.encode("utf-8"))
        if len(kept) >= max_lines:
            break
        if kept_bytes + line_bytes > max_bytes:
            if not kept:
                raw_line = line.encode("utf-8")
                clipped = raw_line[-max_bytes:].decode("utf-8", errors="ignore")
                kept.append(clipped)
                kept_bytes = len(clipped.encode("utf-8"))
            break
        kept.append(line)
        kept_bytes += line_bytes

    kept.reverse()
    return "".join(kept), True, len(kept), total_lines, kept_bytes, total_bytes


def _prune_old_cmd_logs(tmp_dir: str | None, max_age_seconds: float = 86400.0) -> None:
    try:
        base = Path(tmp_dir) if tmp_dir else Path(tempfile.gettempdir())
        cutoff = time.time() - max_age_seconds
        for p in base.glob("swarm-hub-cmd-*.log"):
            try:
                if p.stat().st_mtime < cutoff:
                    p.unlink(missing_ok=True)
            except OSError:
                pass
    except OSError:
        pass


def _write_temp_cmd_log(stdout: str, stderr: str) -> str:
    tmp_dir = "/tmp" if Path("/tmp").is_dir() else None
    _prune_old_cmd_logs(tmp_dir)
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        prefix="swarm-hub-cmd-",
        suffix=".log",
        dir=tmp_dir,
        delete=False,
    ) as fh:
        if stderr:
            fh.write("=== STDOUT ===\n")
            fh.write(stdout)
            if stdout and not stdout.endswith("\n"):
                fh.write("\n")
            fh.write("\n=== STDERR ===\n")
            fh.write(stderr)
        else:
            fh.write(stdout)
        return fh.name


def op_read_file(
    roots: Iterable[str | Path],
    *,
    path: str,
    offset: int = 0,
    max_bytes: int | None = None,
    start_line: int | None = None,
    line_limit: int | None = None,
    limit: int | None = None,
    encoding: str = "utf8",
) -> dict[str, Any]:
    target = resolve_scoped_path(path, roots)
    if not target.exists():
        raise FileNotFoundError(f"File not found: {path}")
    if not target.is_file():
        raise IsADirectoryError(f"Path is not a file: {path}")

    raw = target.read_bytes()
    total_bytes = len(raw)
    sha = _sha256_bytes(raw)
    offset = max(0, int(offset))
    eff_max_bytes = (
        DEFAULT_MAX_BYTES
        if max_bytes is None
        else max(1, min(int(max_bytes), 1048576))
    )

    if encoding == "base64":
        chunk = raw[offset : offset + eff_max_bytes]
        next_offset = offset + len(chunk) if offset + len(chunk) < total_bytes else None
        content = base64.b64encode(chunk).decode("ascii")
        return {
            "path": str(target),
            "encoding": encoding,
            "offset": offset,
            "bytes_read": len(chunk),
            "total_bytes": total_bytes,
            "sha256": sha,
            "next_offset": next_offset,
            "truncated": next_offset is not None,
            "content": content,
        }

    use_line_mode = (
        start_line is not None
        or line_limit is not None
        or limit is not None
        or offset == 0
    )

    if not use_line_mode:
        chunk = raw[offset : offset + eff_max_bytes]
        next_offset = offset + len(chunk) if offset + len(chunk) < total_bytes else None
        content = chunk.decode("utf-8", errors="replace")
        truncated = next_offset is not None
        if truncated:
            content += (
                f"\n[Output truncated: showing bytes {offset}-{offset + len(chunk)} "
                f"of {total_bytes}. Use offset={next_offset} to continue.]"
            )
        return {
            "path": str(target),
            "encoding": encoding,
            "offset": offset,
            "bytes_read": len(chunk),
            "total_bytes": total_bytes,
            "sha256": sha,
            "next_offset": next_offset,
            "truncated": truncated,
            "content": content,
        }

    eff_start_line = 1 if start_line is None else max(1, int(start_line))
    eff_line_limit = (
        int(line_limit)
        if line_limit is not None
        else (int(limit) if limit is not None else DEFAULT_MAX_LINES)
    )
    eff_line_limit = max(1, eff_line_limit)

    text = raw.decode("utf-8", errors="replace")
    lines = text.splitlines(keepends=True)
    total_lines = len(lines)

    if total_lines == 0:
        return {
            "path": str(target),
            "encoding": encoding,
            "offset": 0,
            "bytes_read": 0,
            "total_bytes": total_bytes,
            "sha256": sha,
            "next_offset": None,
            "start_line": 1,
            "end_line": 0,
            "total_lines": 0,
            "next_line": None,
            "truncated": False,
            "content": "",
        }

    if eff_start_line > total_lines:
        return {
            "path": str(target),
            "encoding": encoding,
            "offset": total_bytes,
            "bytes_read": 0,
            "total_bytes": total_bytes,
            "sha256": sha,
            "next_offset": None,
            "start_line": eff_start_line,
            "end_line": eff_start_line - 1,
            "total_lines": total_lines,
            "next_line": None,
            "truncated": False,
            "content": "",
        }

    start_idx = eff_start_line - 1
    start_byte_offset = sum(len(line.encode("utf-8")) for line in lines[:start_idx])

    selected_lines: list[str] = []
    selected_bytes = 0
    truncated_by_bytes = False
    for line in lines[start_idx:]:
        if len(selected_lines) >= eff_line_limit:
            break
        line_bytes = len(line.encode("utf-8"))
        if selected_bytes + line_bytes > eff_max_bytes:
            if not selected_lines:
                raw_line = line.encode("utf-8")
                clipped = raw_line[:eff_max_bytes].decode("utf-8", errors="ignore")
                selected_lines.append(clipped)
                selected_bytes = len(clipped.encode("utf-8"))
            truncated_by_bytes = True
            break
        selected_lines.append(line)
        selected_bytes += line_bytes

    end_line = eff_start_line + len(selected_lines) - 1
    content = "".join(selected_lines)
    truncated = truncated_by_bytes or (end_line < total_lines)
    next_line = (end_line + 1) if end_line < total_lines else None
    next_offset = (
        start_byte_offset + selected_bytes
        if truncated and (start_byte_offset + selected_bytes < total_bytes)
        else None
    )

    if truncated:
        if next_line is not None:
            content += (
                f"\n[Output truncated: showing lines {eff_start_line}-{end_line} of {total_lines} "
                f"({selected_bytes} / {total_bytes} bytes). Use start_line={next_line} to continue.]"
            )
        else:
            content += (
                f"\n[Output truncated: showing lines {eff_start_line}-{end_line} of {total_lines} "
                f"({selected_bytes} / {total_bytes} bytes). Use offset={next_offset} to continue.]"
            )

    return {
        "path": str(target),
        "encoding": encoding,
        "offset": start_byte_offset,
        "bytes_read": selected_bytes,
        "total_bytes": total_bytes,
        "sha256": sha,
        "next_offset": next_offset,
        "start_line": eff_start_line,
        "end_line": end_line,
        "total_lines": total_lines,
        "next_line": next_line,
        "truncated": truncated,
        "content": content,
    }


def op_write_file(
    roots: Iterable[str | Path],
    *,
    path: str,
    content: str,
    overwrite: bool = False,
    encoding: str = "utf8",
) -> dict[str, Any]:
    target = resolve_scoped_path(path, roots)
    if target.exists() and target.is_dir():
        raise IsADirectoryError(f"Path is a directory: {path}")
    if target.exists() and not overwrite:
        raise FileExistsError(f"File already exists (set overwrite=true to replace): {path}")

    target.parent.mkdir(parents=True, exist_ok=True)
    if encoding == "base64":
        data = base64.b64decode(content)
    else:
        data = content.encode("utf-8")
    target.write_bytes(data)

    return {
        "path": str(target),
        "bytes_written": len(data),
        "sha256": _sha256_bytes(data),
        "overwritten": bool(overwrite),
    }


def op_apply_patch(
    roots: Iterable[str | Path],
    *,
    path: str,
    old_text: str | None = None,
    new_text: str | None = None,
    edits: list[dict[str, Any]] | None = None,
    expected_sha256: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    target = resolve_scoped_path(path, roots)
    if not target.exists() or not target.is_file():
        raise FileNotFoundError(f"File not found: {path}")

    raw = target.read_bytes()
    current_sha = _sha256_bytes(raw)
    if expected_sha256 and current_sha != expected_sha256:
        raise ValueError(
            f"sha256_mismatch: expected {expected_sha256}, actual {current_sha}"
        )

    original = raw.decode("utf-8")
    patch_edits: list[dict[str, Any]] = []
    if edits:
        patch_edits.extend(edits)
    elif old_text is not None and new_text is not None:
        patch_edits.append({"old_text": old_text, "new_text": new_text})
    else:
        raise ValueError("Provide either old_text + new_text or edits[]")

    updated = original
    for idx, edit in enumerate(patch_edits):
        o = edit.get("old_text")
        n = edit.get("new_text")
        if o is None or n is None:
            raise ValueError(f"Edit {idx} missing old_text or new_text")
        count = updated.count(o)
        if count == 0:
            raise ValueError(f"Edit {idx} old_text not found in {path}")
        if count > 1:
            raise ValueError(f"Edit {idx} old_text matched {count} times (ambiguous)")
        updated = updated.replace(o, n, 1)

    diff_text = "".join(
        difflib.unified_diff(
            original.splitlines(keepends=True),
            updated.splitlines(keepends=True),
            fromfile=f"a/{path}",
            tofile=f"b/{path}",
        )
    )
    diff_text, diff_truncated, diff_kept_bytes, diff_total_bytes = _truncate_head_bytes(
        diff_text, DEFAULT_MAX_BYTES
    )
    diff_omitted_bytes = diff_total_bytes - diff_kept_bytes
    if diff_truncated:
        diff_text += (
            f"\n[Diff truncated: showing {diff_kept_bytes} / {diff_total_bytes} bytes "
            f"({diff_omitted_bytes} bytes omitted).]"
        )

    new_bytes = updated.encode("utf-8")
    if not dry_run:
        target.write_bytes(new_bytes)

    return {
        "path": str(target),
        "dry_run": bool(dry_run),
        "edits_applied": len(patch_edits),
        "old_sha256": current_sha,
        "new_sha256": _sha256_bytes(new_bytes),
        "diff_truncated": diff_truncated,
        "diff_omitted_bytes": diff_omitted_bytes,
        "diff": diff_text,
    }


def op_list_directory(
    roots: Iterable[str | Path],
    *,
    path: str = ".",
    limit: int = 100,
    offset: int = 0,
) -> dict[str, Any]:
    target = resolve_scoped_path(path, roots)
    if not target.exists():
        raise FileNotFoundError(f"Directory not found: {path}")
    if not target.is_dir():
        raise NotADirectoryError(f"Path is not a directory: {path}")

    limit = max(1, min(int(limit), 500))
    offset = max(0, int(offset))
    items = sorted(target.iterdir(), key=lambda p: p.name.lower())
    page = items[offset : offset + limit]
    entries = []
    for item in page:
        try:
            st = item.stat()
            size = st.st_size
        except OSError:
            size = 0
        entries.append(
            {
                "name": item.name,
                "type": "directory" if item.is_dir() else "file",
                "bytes": size,
            }
        )
    next_offset = offset + len(page) if offset + len(page) < len(items) else None
    return {
        "path": str(target),
        "entries": entries,
        "total": len(items),
        "next_offset": next_offset,
    }


def op_search_files(
    roots: Iterable[str | Path],
    *,
    query: str,
    path: str = ".",
    max_results: int = 50,
    glob: str | None = None,
    is_regex: bool = False,
    filename_only: bool = False,
) -> dict[str, Any]:
    target = resolve_scoped_path(path, roots)
    if not target.exists():
        raise FileNotFoundError(f"Path not found: {path}")

    max_results = max(1, min(int(max_results), 200))
    pattern = re.compile(query, re.IGNORECASE) if is_regex else None
    q_lower = query.lower()
    glob_pat = glob.strip() if isinstance(glob, str) and glob.strip() else None
    matches: list[dict[str, Any]] = []
    omitted = 0

    def _match_text(text: str) -> bool:
        return bool(pattern.search(text)) if pattern else (q_lower in text.lower())

    def _match_glob(rel_path: str, fname: str) -> bool:
        if not glob_pat:
            return True
        return fnmatch.fnmatch(fname, glob_pat) or fnmatch.fnmatch(rel_path, glob_pat)

    def _record(item: dict[str, Any]) -> None:
        nonlocal omitted
        if len(matches) < max_results:
            matches.append(item)
        else:
            omitted += 1

    for dirpath, dirnames, filenames in os.walk(target):
        dirnames[:] = sorted(
            d
            for d in dirnames
            if d not in SKIP_DIRS and d.lower() not in SENSITIVE_PATH_COMPONENTS
        )
        for fname in sorted(filenames):
            fpath_raw = Path(dirpath) / fname
            try:
                fpath = resolve_scoped_path(fpath_raw, roots)
            except PathEscapeError:
                continue
            try:
                rel = str(fpath_raw.relative_to(target))
            except ValueError:
                rel = str(fpath)

            if not _match_glob(rel, fname):
                continue

            if filename_only:
                if _match_text(rel) or _match_text(fname):
                    _record({"path": rel, "line": 0, "text": fname})
                continue

            if _match_text(fname):
                _record({"path": rel, "line": 0, "text": f"[filename] {fname}"})

            try:
                if fpath.stat().st_size > 2 * 1024 * 1024:
                    continue
                text = fpath.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue

            for line_no, line in enumerate(text.splitlines(), start=1):
                if _match_text(line):
                    _record({"path": rel, "line": line_no, "text": line[:300]})

    truncated = omitted > 0
    total_matches = len(matches) + omitted
    result: dict[str, Any] = {
        "root": str(target),
        "query": query,
        "glob": glob_pat,
        "matches": matches,
        "total_matches": total_matches,
        "omitted": omitted,
        "truncated": truncated,
    }
    if truncated:
        result["footer"] = (
            f"[Output truncated: showing {len(matches)} of {total_matches} matches "
            f"({omitted} omitted). Narrow with glob or increase max_results.]"
        )
    return result


def _kill_process_tree(proc: subprocess.Popen[Any]) -> None:
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
            )
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except Exception:  # noqa: BLE001
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass


def _read_temp_file_utf8(fobj: Any) -> str:
    try:
        fobj.flush()
        fobj.seek(0)
        return fobj.read().decode("utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        return ""


def op_run_command(
    roots: Iterable[str | Path],
    *,
    command: str,
    cwd: str = ".",
    timeout_seconds: float = 30.0,
) -> dict[str, Any]:
    workdir = resolve_scoped_path(cwd, roots)
    if not workdir.is_dir():
        raise NotADirectoryError(f"cwd is not a directory: {cwd}")

    timeout = max(1.0, min(float(timeout_seconds), 300.0))
    timed_out = False
    returncode = -1
    stdout_str = ""
    stderr_str = ""

    with tempfile.TemporaryFile() as out_f, tempfile.TemporaryFile() as err_f:
        popen_kwargs: dict[str, Any] = {
            "shell": True,
            "cwd": str(workdir),
            "stdout": out_f,
            "stderr": err_f,
            "stdin": subprocess.DEVNULL,
        }
        if os.name == "nt":
            popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        else:
            popen_kwargs["start_new_session"] = True

        proc = subprocess.Popen(command, **popen_kwargs)
        try:
            returncode = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill_process_tree(proc)
            try:
                proc.wait(timeout=3)
            except Exception:  # noqa: BLE001
                pass
            returncode = -1

        stdout_str = _read_temp_file_utf8(out_f)
        stderr_str = _read_temp_file_utf8(err_f)

    if timed_out:
        msg = f"\n[Command timed out after {timeout:.1f}s and process tree was terminated]"
        stderr_str = (stderr_str + msg).lstrip("\n")

    out_tail, out_trunc, out_kept_lines, out_total_lines, out_kept_bytes, out_total_bytes = (
        _truncate_tail_lines_bytes(stdout_str)
    )
    err_tail, err_trunc, err_kept_lines, err_total_lines, err_kept_bytes, err_total_bytes = (
        _truncate_tail_lines_bytes(stderr_str)
    )

    truncated = out_trunc or err_trunc
    full_output_path: str | None = None
    if truncated:
        full_output_path = _write_temp_cmd_log(stdout_str, stderr_str)
        if out_trunc:
            out_tail += (
                f"\n[Output truncated: showing last {out_kept_lines} of {out_total_lines} lines "
                f"({out_kept_bytes} / {out_total_bytes} bytes). Full output saved to: {full_output_path}]"
            )
        if err_trunc:
            err_tail += (
                f"\n[Output truncated: showing last {err_kept_lines} of {err_total_lines} lines "
                f"({err_kept_bytes} / {err_total_bytes} bytes). Full output saved to: {full_output_path}]"
            )

    return {
        "cwd": str(workdir),
        "exit_code": returncode,
        "stdout": out_tail,
        "stderr": err_tail,
        "ok": (not timed_out) and (returncode == 0),
        "timed_out": timed_out,
        "truncated": truncated,
        "full_output_path": full_output_path,
    }


_DANGEROUS_GIT_PREFIXES = (
    "-c",
    "--config-env",
    "--exec-path",
    "--ext-diff",
    "--upload-pack",
    "--receive-pack",
    "--git-dir",
    "--work-tree",
    "--paginate",
)


def _validate_git_extra_args(extra_args: list[str] | None) -> list[str]:
    extras = [str(a) for a in (extra_args or [])]
    for arg in extras:
        for prefix in _DANGEROUS_GIT_PREFIXES:
            if arg == prefix or arg.startswith(prefix + "="):
                raise ValueError(f"Disallowed git argument: '{arg}'")
    return extras


def _git_action_to_args(action: str, extra_args: list[str] | None) -> list[str]:
    extras = _validate_git_extra_args(extra_args)
    if action == "branches":
        return ["branch", "-a", *extras]
    if action == "remotes":
        return ["remote", "-v", *extras]
    if action == "tags":
        return ["tag", *extras]
    if action == "stash_list":
        return ["stash", "list", *extras]
    return [action, *extras]


def op_git_read(
    roots: Iterable[str | Path],
    *,
    repo_path: str = ".",
    action: str = "status",
    args: list[str] | None = None,
    max_output_chars: int = 16000,
    timeout_seconds: float = 15.0,
) -> dict[str, Any]:
    if action not in GIT_READ_ACTIONS:
        raise ValueError(f"Disallowed git_read action: '{action}'")
    repo = resolve_scoped_path(repo_path, roots)
    cmd = ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-C", str(repo)]
    cmd.extend(_git_action_to_args(action, args))
    eff_timeout = max(1.0, min(float(timeout_seconds), 60.0))
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=eff_timeout,
        )
    except subprocess.TimeoutExpired:
        return {
            "repo_path": str(repo),
            "action": action,
            "exit_code": -1,
            "stdout": "",
            "stderr": f"[git_read timed out after {eff_timeout:.1f}s]",
            "ok": False,
            "timed_out": True,
        }
    limit = max(500, min(int(max_output_chars), 64000))
    return {
        "repo_path": str(repo),
        "action": action,
        "exit_code": proc.returncode,
        "stdout": proc.stdout[:limit],
        "stderr": proc.stderr[:limit],
        "ok": proc.returncode == 0,
    }


def op_git_exec(
    roots: Iterable[str | Path],
    *,
    repo_path: str = ".",
    action: str = "status",
    args: list[str] | None = None,
    timeout_seconds: float = 30.0,
) -> dict[str, Any]:
    if action not in GIT_EXEC_ACTIONS:
        raise ValueError(f"Disallowed git_exec action: '{action}'")
    repo = resolve_scoped_path(repo_path, roots)
    cmd = ["git", "-C", str(repo)]
    cmd.extend(_git_action_to_args(action, args))
    eff_timeout = max(1.0, min(float(timeout_seconds), 120.0))
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=eff_timeout,
        )
    except subprocess.TimeoutExpired:
        return {
            "repo_path": str(repo),
            "action": action,
            "exit_code": -1,
            "stdout": "",
            "stderr": f"[git_exec timed out after {eff_timeout:.1f}s]",
            "ok": False,
            "timed_out": True,
        }
    return {
        "repo_path": str(repo),
        "action": action,
        "exit_code": proc.returncode,
        "stdout": proc.stdout,
        "stderr": proc.stderr,
        "ok": proc.returncode == 0,
    }


def dispatch_device_tool(
    roots: Iterable[str | Path],
    tool: str,
    arguments: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Execute a named dev tool within `roots`."""
    norm_roots = normalize_roots(roots)
    args = dict(arguments or {})
    # Strip routing/auth args if ever forwarded
    args.pop("device", None)
    args.pop("device_key", None)

    if tool == "read_file":
        return op_read_file(norm_roots, **args)
    if tool == "write_file":
        return op_write_file(norm_roots, **args)
    if tool == "apply_patch":
        return op_apply_patch(norm_roots, **args)
    if tool == "list_directory":
        return op_list_directory(norm_roots, **args)
    if tool == "search_files":
        return op_search_files(norm_roots, **args)
    if tool == "run_command":
        return op_run_command(norm_roots, **args)
    if tool == "git_read":
        return op_git_read(norm_roots, **args)
    if tool == "git_exec":
        return op_git_exec(norm_roots, **args)
    raise ValueError(f"Unknown device tool: '{tool}'")


__all__ = [
    "DEFAULT_CAPABILITIES",
    "PathEscapeError",
    "dispatch_device_tool",
    "op_apply_patch",
    "op_git_exec",
    "op_git_read",
    "op_list_directory",
    "op_read_file",
    "op_run_command",
    "op_search_files",
    "op_write_file",
]
