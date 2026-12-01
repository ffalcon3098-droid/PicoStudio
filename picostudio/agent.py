"""
PicoStudio Local Coding Agent v3 (16-Step Loop · AST Repo Map · Git Tools · Instant Syntax Feedback · Context Compaction · Batch Turn Undo).

Gives local coding models (Qwen3-Coder-30B-A3B, Inkling 2 Mini, Qwen2.5-Coder) real IDE superpowers:
  - Fast Mode: instant project-snapshot response without tool overhead
  - Plan + Approval Mode: read-only codebase inspection -> structured multi-file plan card -> user approval
  - Agent v3 Mode + Auto-Verify Self-Heal:
      * Read tools: list_files, read_file, search_code, repo_map (AST outline), find_symbols, git_status, git_diff
      * Write/Exec tools: edit_file, write_file (both with instant syntax diagnostics), delete_file (undo-recorded), run_terminal
      * Smart context compaction keeps 16-step multi-file runs fast inside 32K context
      * Consecutive duplicate tool-call loop guard prevents wasted steps
      * Automatically detects and runs workspace tests after edits, feeding failures back for self-healing
      * Emits turn_checkpoint with all turn undo_ids for 1-click full-turn rollback
  - Streams structured SSE events (status, metrics, tool, tool_result, file_changed, plan_ready, verify, turn_checkpoint, delta, done, error).

Licensed under the Apache License, Version 2.0.
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid
from typing import Any, Iterator

from picostudio import diagnostics, git_ops, symbols
from picostudio.arbiter import GPUArbiter
from picostudio.veliq_bridge import VeliqBridge
from picostudio.workspace import Workspace

AGENT_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "project_overview",
            "description": "Get a compact 1-shot project overview (manifests, directory/language counts, largest core files). Call FIRST when reviewing or orienting in a project.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_files",
            "description": "List files in subdir ('' for root).",
            "parameters": {"type": "object", "properties": {"subdir": {"type": "string"}}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read text file with 1-based start_line/end_line.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "start_line": {"type": "integer"},
                    "end_line": {"type": "integer"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_code",
            "description": "Grep substring across source files.",
            "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "repo_map",
            "description": "Get a compact AST/symbol map (classes, functions, methods, line numbers) of workspace code files.",
            "parameters": {
                "type": "object",
                "properties": {
                    "subdir": {"type": "string", "description": "Optional relative subdirectory filter."},
                    "max_files": {"type": "integer", "description": "Maximum files to include (default 25)."},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "find_symbols",
            "description": "Find class, function, method, or interface definitions across the workspace by name.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Symbol name or substring to match."},
                    "exact": {"type": "boolean", "description": "If true, match exact symbol name."},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "git_status",
            "description": "Inspect current git branch and staged/unstaged/untracked changes.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "git_diff",
            "description": "View unified git diff for a specific file or the whole workspace.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Optional relative file path (empty for all)."},
                    "staged": {"type": "boolean", "description": "If true, show staged diff."},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit_file",
            "description": "Replace exact target text block inside an existing file with replacement text. Runs instant syntax check.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "target": {"type": "string"},
                    "replacement": {"type": "string"},
                },
                "required": ["path", "target", "replacement"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Create or overwrite a file with full content. Runs instant syntax check.",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delete_file",
            "description": "Safely delete a file inside the workspace (recorded for undo).",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_terminal",
            "description": "Run PowerShell command in project root (with PYTHONPATH set).",
            "parameters": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]},
        },
    },
]

READONLY_TOOL_NAMES = {
    "project_overview", "list_files", "read_file", "search_code",
    "repo_map", "find_symbols", "git_status", "git_diff",
}
READONLY_AGENT_TOOLS = [t for t in AGENT_TOOLS if t["function"]["name"] in READONLY_TOOL_NAMES]
KNOWN_TOOL_NAMES = {t["function"]["name"] for t in AGENT_TOOLS}
_CODE_MAP_EXTS = {".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".rs", ".go"}


def detect_test_command(ws: Workspace) -> str | None:
    """Auto-detect the best local test command for the active workspace."""
    tests_dir = ws.root / "tests"
    has_pytest_cfg = any((ws.root / f).is_file() for f in ("pytest.ini", "conftest.py"))
    if not has_pytest_cfg and (ws.root / "pyproject.toml").is_file():
        try:
            has_pytest_cfg = "pytest" in (ws.root / "pyproject.toml").read_text(encoding="utf-8", errors="replace").lower()
        except OSError:
            pass
    if tests_dir.is_dir() and any(tests_dir.glob("test_*.py")):
        return "py -m pytest -q" if has_pytest_cfg else "py -m unittest discover -s tests -v"
    if any(ws.root.glob("test_*.py")):
        return "py -m pytest -q" if has_pytest_cfg else "py -m unittest discover -v"
    if (ws.root / "Cargo.toml").is_file():
        return "cargo test"
    if (ws.root / "go.mod").is_file():
        return "go test ./..."
    pkg_json = ws.root / "package.json"
    if pkg_json.is_file():
        try:
            pkg = json.loads(pkg_json.read_text(encoding="utf-8", errors="replace"))
            t_cmd = str((pkg.get("scripts") or {}).get("test") or "")
            if t_cmd and "no test specified" not in t_cmd.lower():
                return "npm test"
        except Exception:
            pass
    return None


_SENSITIVE_ENV_TOKENS = ("API_KEY", "SECRET", "TOKEN", "PASSWORD", "PASSWD", "CREDENTIAL", "PRIVATE_KEY")


def _build_ws_env(ws: Workspace) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not any(tok in k.upper() for tok in _SENSITIVE_ENV_TOKENS)
    }
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(ws.root) + (os.pathsep + existing_pp if existing_pp else "")
    env["PYTHONDONTWRITEBYTECODE"] = "1"  # Avoid same-second/same-size stale .pyc during self-heal loops
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _kill_proc_tree(proc: subprocess.Popen[Any]) -> None:
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True, creationflags=flags)
        else:
            proc.kill()
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _run_cancellable_shell(
    ws: Workspace,
    cmd: str,
    *,
    timeout: int = 45,
    cancel_event: threading.Event | None = None,
) -> tuple[int, str, bool, bool]:
    """Run a shell command with 100ms cancel polling and clean process-tree kill. Returns (rc, output, timed_out, cancelled)."""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    env = _build_ws_env(ws)
    ps_cmd = "[Console]::OutputEncoding=[Text.Encoding]::UTF8; $OutputEncoding=[Text.Encoding]::UTF8; " + cmd
    argv = ["powershell", "-NoProfile", "-Command", ps_cmd] if os.name == "nt" else ["/bin/sh", "-c", cmd]
    proc = subprocess.Popen(
        argv,
        cwd=str(ws.root),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=flags,
    )
    chunks: list[str] = []

    def _reader() -> None:
        assert proc.stdout is not None
        try:
            for ln in proc.stdout:
                chunks.append(ln)
                if sum(len(c) for c in chunks) > 120_000:
                    break
        except Exception:
            pass
        finally:
            try:
                proc.stdout.close()
            except Exception:
                pass

    rt = threading.Thread(target=_reader, daemon=True)
    rt.start()
    deadline = time.monotonic() + max(1, timeout)
    while proc.poll() is None:
        if cancel_event is not None and cancel_event.is_set():
            _kill_proc_tree(proc)
            rt.join(timeout=0.5)
            return -1, "".join(chunks).strip(), False, True
        if time.monotonic() > deadline:
            _kill_proc_tree(proc)
            rt.join(timeout=0.5)
            return 124, "".join(chunks).strip(), True, False
        time.sleep(0.1)
    rt.join(timeout=1.0)
    return int(proc.returncode or 0), "".join(chunks).strip(), False, False


def run_workspace_tests(
    ws: Workspace,
    custom_cmd: str | None = None,
    timeout: int = 45,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Execute workspace tests and return structured pass/fail diagnostics."""
    cmd = (custom_cmd or "").strip() or detect_test_command(ws)
    if not cmd:
        return {"ran": False, "passed": True, "command": "", "exit_code": 0, "output": "No automated test command detected in workspace."}
    try:
        rc, out, timed_out, cancelled = _run_cancellable_shell(ws, cmd, timeout=timeout, cancel_event=cancel_event)
        if cancelled:
            return {"ran": True, "passed": False, "command": cmd, "exit_code": -1, "output": "Test command cancelled by user."}
        if timed_out:
            return {"ran": True, "passed": False, "command": cmd, "exit_code": 124, "output": f"Test command timed out ({timeout}s)."}
        return {
            "ran": True,
            "passed": rc == 0,
            "command": cmd,
            "exit_code": rc,
            "output": out[-3500:],
        }
    except Exception as exc:
        return {"ran": True, "passed": False, "command": cmd, "exit_code": 1, "output": str(exc)}


def build_project_overview(ws: Workspace, max_chars: int = 3800) -> str:
    """Compact 1-shot architecture summary (manifests, dir/language breakdown, largest code files)."""
    items = ws.list_tree(max_depth=5, max_items=600)
    files = [it for it in items if it.get("kind") == "file"]
    dir_counts: dict[str, int] = {}
    ext_counts: dict[str, int] = {}
    code_files: list[tuple[int, str]] = []
    for it in files:
        rel = it["path"]
        sz = int(it.get("size") or 0)
        parts = rel.split("/")
        top = parts[0] + "/" if len(parts) > 1 else "(root)"
        dir_counts[top] = dir_counts.get(top, 0) + 1
        ext = pathlib.Path(rel).suffix.lower() or "(no-ext)"
        ext_counts[ext] = ext_counts.get(ext, 0) + 1
        if ext in _CODE_MAP_EXTS and sz <= 300_000 and ".test." not in rel.lower() and "__tests__" not in rel.lower():
            try:
                nl = (ws.root / rel).read_text(encoding="utf-8", errors="replace").count("\n") + 1
            except OSError:
                nl = max(1, sz // 40)
            code_files.append((nl, rel))

    lines: list[str] = [f"Project Overview: `{ws.root.name}` ({len(files)} files indexed)"]
    lines.append("Directories: " + ", ".join(f"{k}({v})" for k, v in sorted(dir_counts.items(), key=lambda x: -x[1])[:10]))
    lines.append("Languages/Exts: " + ", ".join(f"{k}:{v}" for k, v in sorted(ext_counts.items(), key=lambda x: -x[1])[:10]))
    pkg_p = ws.root / "package.json"
    if pkg_p.is_file():
        try:
            pkg = json.loads(pkg_p.read_text(encoding="utf-8", errors="replace"))
            deps = list((pkg.get("dependencies") or {}).keys())[:15]
            scripts = list((pkg.get("scripts") or {}).keys())[:10]
            lines.append(f"package.json: name={pkg.get('name')} v{pkg.get('version')} | scripts={scripts} | deps={deps}")
        except Exception:
            pass
    for cargo_rel in ("Cargo.toml", "src-tauri/Cargo.toml"):
        cp = ws.root / cargo_rel
        if cp.is_file():
            try:
                ctxt = cp.read_text(encoding="utf-8", errors="replace")
                deps = re.findall(r"^([A-Za-z0-9_-]+)\s*=", ctxt[ctxt.find("[dependencies]"):] if "[dependencies]" in ctxt else "", re.M)[:20]
                lines.append(f"{cargo_rel}: deps={deps}")
            except Exception:
                pass
    rdm = ws.root / "README.md"
    if rdm.is_file():
        rhead = "\n".join(rdm.read_text(encoding="utf-8", errors="replace").splitlines()[:12])[:550]
        lines.append(f"README excerpt:\n{rhead}")
    code_files.sort(key=lambda x: -x[0])
    if code_files:
        lines.append("Key/largest code files (lines):")
        for nl, rel in code_files[:28]:
            lines.append(f"  - {rel} ({nl}L)")
    return "\n".join(lines)[:max_chars]


def build_repo_map(ws: Workspace, subdir: str = "", max_files: int = 25, max_chars: int = 7800) -> str:
    """Build a compact AST/symbol outline across workspace code files for fast codebase orientation."""
    sub_clean = (subdir or "").strip().replace("\\", "/").strip("/")
    if sub_clean:
        ws.safe_path(sub_clean)  # Enforce path safety
    limit = max(1, min(60, int(max_files or 25)))
    blocks: list[str] = []
    file_count = 0
    total_chars = 0
    for item in ws.list_tree(max_depth=4, max_items=400):
        if item["kind"] != "file" or item["size"] > 200_000:
            continue
        rel = item["path"]
        if sub_clean and not (rel == sub_clean or rel.startswith(sub_clean + "/")):
            continue
        if pathlib.Path(rel).suffix.lower() not in _CODE_MAP_EXTS:
            continue
        try:
            content = (ws.root / rel).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        n_lines = content.count("\n") + (1 if content else 0)
        syms = symbols.extract_file_symbols(rel, content)
        lines = [f"{rel} ({n_lines}L):"]
        if syms:
            for s in syms[:35]:
                indent = "    " if "." in s["name"] else "  "
                lines.append(f"{indent}L{s['line']} {s['kind']} {s['name']}")
            if len(syms) > 35:
                lines.append(f"  ... (+{len(syms) - 35} more symbols)")
        else:
            lines.append("  (no top-level symbols)")
        blk = "\n".join(lines)
        if total_chars + len(blk) > max_chars:
            blocks.append("... (repo_map truncated for context budget)")
            break
        blocks.append(blk)
        total_chars += len(blk) + 1
        file_count += 1
        if file_count >= limit:
            break
    if not blocks:
        return f"No supported source files ({', '.join(sorted(_CODE_MAP_EXTS))}) found" + (f" under '{sub_clean}'." if sub_clean else ".")
    return f"Repo Map ({file_count} files):\n" + "\n".join(blocks)


def _format_syntax_feedback(rel_path: str, content: str) -> tuple[str, list[dict[str, Any]]]:
    diags = diagnostics.check_syntax(rel_path, content)
    if not diags:
        return "", []
    parts = [f"Line {d.get('line', 1)}: {d.get('message', 'Syntax error')}" for d in diags[:5]]
    msg = "\n[SYNTAX ERROR] " + "; ".join(parts) + "\nFix this syntax error immediately before finishing."
    return msg, diags


def estimate_context_tokens(conv: list[dict[str, Any]]) -> int:
    """Fast local token estimate (~4 chars/token) for telemetry and compaction decisions."""
    chars = 0
    for m in conv:
        c = m.get("content")
        if isinstance(c, str):
            chars += len(c)
        elif isinstance(c, list):
            for part in c:
                if isinstance(part, dict) and part.get("type") == "text":
                    chars += len(str(part.get("text") or ""))
                else:
                    chars += 256  # approximate image token cost
        tcs = m.get("tool_calls")
        if tcs:
            chars += len(json.dumps(tcs, ensure_ascii=False))
    return max(1, chars // 4)


def compact_conversation(
    conv: list[dict[str, Any]],
    *,
    keep_recent_tool_msgs: int = 4,
    max_total_chars: int = 88000,
) -> tuple[list[dict[str, Any]], bool]:
    """
    Hysteresis/epoch KV-cache-friendly compaction:
    NEVER mutates earlier messages while total_chars <= max_total_chars (preserving 100% KV prefix hits!).
    Only when crossing the high-water mark, batch-compacts older tool outputs once while keeping recent ones verbatim.
    """
    tool_indices = [i for i, m in enumerate(conv) if m.get("role") == "tool"]
    total_chars = estimate_context_tokens(conv) * 4
    if total_chars <= max_total_chars or len(tool_indices) <= keep_recent_tool_msgs:
        return conv, False

    cutoff_idx = tool_indices[-keep_recent_tool_msgs]
    compacted: list[dict[str, Any]] = []
    did_compact = False
    for i, m in enumerate(conv):
        if i < cutoff_idx and m.get("role") == "tool" and isinstance(m.get("content"), str):
            txt = m["content"]
            if len(txt) > 520 and not txt.startswith("[Compacted"):
                lines = txt.splitlines()
                head = "\n".join(lines[:3])[:220]
                tail = "\n".join(lines[-2:])[:140] if len(lines) > 5 else ""
                summary = f"[Compacted older tool output: {len(txt)} chars, {len(lines)} lines]\n{head}"
                if tail:
                    summary += f"\n...\n{tail}"
                compacted.append({**m, "content": summary})
                did_compact = True
                continue
        if i < cutoff_idx and m.get("role") == "assistant" and isinstance(m.get("tool_calls"), list):
            new_tcs: list[dict[str, Any]] = []
            tc_changed = False
            for tc in m["tool_calls"]:
                fn = tc.get("function") if isinstance(tc, dict) else None
                raw_args = fn.get("arguments") if isinstance(fn, dict) else None
                if isinstance(raw_args, str) and len(raw_args) > 900:
                    try:
                        parsed = json.loads(raw_args)
                        if isinstance(parsed, dict) and "content" in parsed and len(str(parsed["content"])) > 500:
                            parsed["content"] = f"[Compacted {len(str(parsed['content']))} chars]"
                            new_tcs.append({**tc, "function": {**fn, "arguments": json.dumps(parsed, ensure_ascii=False)}})
                            tc_changed = True
                            continue
                    except Exception:
                        pass
                new_tcs.append(tc)
            if tc_changed:
                compacted.append({**m, "tool_calls": new_tcs})
                did_compact = True
                continue
        compacted.append(m)
    return compacted, did_compact


def _extract_balanced_json_objects(text: str) -> list[str]:
    """Extract balanced `{...}` JSON objects safely (handles nested braces & strings)."""
    objs: list[str] = []
    n = len(text)
    i = 0
    while i < n:
        if text[i] != "{":
            i += 1
            continue
        depth = 0
        in_str = False
        esc = False
        start = i
        j = i
        while j < n:
            ch = text[j]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
            else:
                if ch == '"':
                    in_str = True
                elif ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        objs.append(text[start:j + 1])
                        i = j + 1
                        break
            j += 1
        else:
            break
        if depth != 0:
            i += 1
    return objs


def _extract_fallback_tool_calls(text: str, step: int, allowed: set[str] | None = None) -> list[dict[str, Any]]:
    """
    Parse fallback tool calls emitted as text when a model omits structured `tool_calls`:
      - `<tool_call>{...}</tool_call>` (balanced JSON, supports nested braces & Llama `parameters` alias)
      - Qwen3 XML `<function=name><parameter=k>v</parameter></function>`
      - Fenced ```json {...} ``` blocks or bare JSON tool call objects
    """
    valid_names = allowed if allowed is not None else KNOWN_TOOL_NAMES
    found: list[dict[str, Any]] = []

    def _try_add(obj: Any) -> None:
        if not isinstance(obj, dict):
            return
        name = obj.get("name")
        args = obj.get("arguments")
        if args is None and isinstance(obj.get("parameters"), dict):
            args = obj["parameters"]
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except Exception:
                return
        if name in valid_names and isinstance(args, dict):
            found.append({
                "id": f"fb_{step}_{len(found)}",
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
            })

    def _coerce_xml_val(key: str, raw_val: str) -> Any:
        val = raw_val.strip("\n")
        if key in {"start_line", "end_line", "max_files", "timeout"} and val.strip().isdigit():
            return int(val.strip())
        if key in {"staged", "exact"} and val.strip().lower() in ("true", "false"):
            return val.strip().lower() == "true"
        return val

    # 1) <tool_call>...</tool_call>
    for blk in re.findall(r"<tool_call>([\s\S]*?)</tool_call>", text):
        fn_m = re.search(r"<function=([A-Za-z0-9_]+)>([\s\S]*?)</function>", blk)
        if fn_m and fn_m.group(1) in valid_names:
            args_dict = {
                pm.group(1): _coerce_xml_val(pm.group(1), pm.group(2))
                for pm in re.finditer(r"<parameter=([A-Za-z0-9_]+)>([\s\S]*?)</parameter>", fn_m.group(2))
            }
            _try_add({"name": fn_m.group(1), "arguments": args_dict})
            continue
        for raw in _extract_balanced_json_objects(blk):
            try:
                _try_add(json.loads(raw))
            except Exception:
                continue

    # 2) Bare Qwen3 XML
    if not found:
        for fn_m in re.finditer(r"<function=([A-Za-z0-9_]+)>([\s\S]*?)</function>", text):
            if fn_m.group(1) in valid_names:
                args_dict = {
                    pm.group(1): _coerce_xml_val(pm.group(1), pm.group(2))
                    for pm in re.finditer(r"<parameter=([A-Za-z0-9_]+)>([\s\S]*?)</parameter>", fn_m.group(2))
                }
                _try_add({"name": fn_m.group(1), "arguments": args_dict})

    # 3) Fenced ```json ... ``` blocks
    if not found:
        for fence in re.findall(r"```(?:json)?\s*\n([\s\S]*?)```", text):
            for raw in _extract_balanced_json_objects(fence):
                try:
                    _try_add(json.loads(raw))
                except Exception:
                    continue

    # 4) Bare JSON tool-call objects
    if not found:
        for raw in _extract_balanced_json_objects(text):
            try:
                _try_add(json.loads(raw))
            except Exception:
                continue

    return found


_DANGEROUS_CMD_PATTERNS = [
    re.compile(r"\brm\s+[^\n]*(-[a-z]*r[a-z]*f|-[a-z]*f[a-z]*r|-r\b[^\n]*-f\b|-f\b[^\n]*-r\b)", re.I | re.S),
    re.compile(r"\b(remove-item|ri|del|erase|rmdir|rd)\b[^\n]*(-rec\w*[^\n]*-fo\w*|-fo\w*[^\n]*-rec\w*|-r\b[^\n]*-fo\w*|/[sqf]\s*[^\n]*/[sqf])", re.I | re.S),
    re.compile(r"\bgit\s+(reset\s+--hard|clean\s+-[a-z]*f|push\s+[^\n]*(--force|-f\b)|checkout\s+--\s+\.|restore\s+\.)", re.I | re.S),
    re.compile(r"\b(invoke-expression|iex)\b|\|\s*(sh|bash|powershell|pwsh)\b|-(enc|encodedcommand)\b", re.I | re.S),
    re.compile(r"\[(?:system\.)?io\.(?:directory|file)\]::delete\b|\bshutil\.rmtree\b|\bfs\.rmSync\b", re.I | re.S),
    re.compile(r"\b(format-volume|format\s+[a-z]:|diskpart|shutdown|stop-computer|reg\s+delete)\b", re.I | re.S),
]


def _deobfuscate_shell_cmd(cmd: str) -> str:
    """Normalize PowerShell backtick escapes & quote-splitting before safety checks."""
    s = re.sub(r"`([A-Za-z0-9_\-/])", r"\1", cmd or "")
    s = re.sub(r"\s+", " ", s)
    return s


def is_dangerous_command(cmd: str) -> str | None:
    """Return matched safety reason if an agent terminal command is destructive, else None."""
    norm = _deobfuscate_shell_cmd(cmd)
    for cand in (cmd or "", norm):
        for pat in _DANGEROUS_CMD_PATTERNS:
            if pat.search(cand):
                return f"Security block: destructive command cannot be auto-run by the agent (`{pat.pattern[:48]}`). Ask the user to run it manually in the terminal."
    return None


def _apply_fuzzy_edit(old_text: str, target: str, replacement: str) -> tuple[str | None, str]:
    """
    3-tier local-LLM-friendly edit matcher:
      1) Exact substring match (must be unique)
      2) Trailing-whitespace-normalized line-block match
      3) Leading/trailing-whitespace-normalized block match (preserves file's original indentation)
    Returns (new_content_or_None, mode_or_error_reason).
    """
    if not target:
        return None, "Empty target text."
    c = old_text.count(target)
    if c == 1:
        return old_text.replace(target, replacement, 1), "exact"
    if c > 1:
        return None, f"Ambiguous edit — target appears {c} times. Include 1-2 surrounding lines."

    old_lines = old_text.splitlines(keepends=True)
    tgt_lines = target.splitlines()
    rep_lines = replacement.splitlines()
    if not tgt_lines:
        return None, "Empty target text."
    n_tgt = len(tgt_lines)

    # Tier 2: trailing whitespace normalized
    tgt_r = [ln.rstrip() for ln in tgt_lines]
    old_r = [ln.rstrip("\r\n").rstrip() for ln in old_lines]
    hits_r = [i for i in range(len(old_r) - n_tgt + 1) if old_r[i:i + n_tgt] == tgt_r]
    if len(hits_r) == 1:
        idx = hits_r[0]
        eol = "\n" if old_lines[idx].endswith("\n") else ""
        new_block = [ln + "\n" for ln in rep_lines[:-1]] + ([rep_lines[-1] + eol] if rep_lines else [])
        return "".join(old_lines[:idx] + new_block + old_lines[idx + n_tgt:]), "fuzzy-rstrip"
    if len(hits_r) > 1:
        return None, f"Ambiguous edit — fuzzy match appears {len(hits_r)} times. Include more context."

    # Tier 3: stripped line-block match (re-indents replacement to match file's base indent)
    tgt_s = [ln.strip() for ln in tgt_lines]
    if any(tgt_s):
        old_s = [ln.strip() for ln in old_lines]
        hits_s = [i for i in range(len(old_s) - n_tgt + 1) if old_s[i:i + n_tgt] == tgt_s]
        if len(hits_s) == 1:
            idx = hits_s[0]
            file_indent = ""
            tgt_indent = ""
            for k in range(n_tgt):
                if tgt_lines[k].strip():
                    file_indent = old_lines[idx + k][:len(old_lines[idx + k]) - len(old_lines[idx + k].lstrip())]
                    tgt_indent = tgt_lines[k][:len(tgt_lines[k]) - len(tgt_lines[k].lstrip())]
                    break
            adjusted: list[str] = []
            for ln in rep_lines:
                if not ln.strip():
                    adjusted.append("")
                elif tgt_indent and ln.startswith(tgt_indent):
                    adjusted.append(file_indent + ln[len(tgt_indent):])
                elif not tgt_indent:
                    adjusted.append(file_indent + ln)
                else:
                    adjusted.append(file_indent + ln.lstrip() if file_indent else ln)
            eol = "\n" if old_lines[idx + n_tgt - 1].endswith("\n") else ""
            new_block = [ln + "\n" for ln in adjusted[:-1]] + ([adjusted[-1] + eol] if adjusted else [])
            return "".join(old_lines[:idx] + new_block + old_lines[idx + n_tgt:]), "fuzzy-indent"
        if len(hits_s) > 1:
            return None, f"Ambiguous edit — indent-insensitive match appears {len(hits_s)} times. Include more context."

    return None, "Target text not found. Read the file first and copy exact lines."


def execute_tool(
    ws: Workspace,
    name: str,
    args: dict[str, Any],
    *,
    compact_budget: bool = False,
    cancel_event: threading.Event | None = None,
) -> tuple[str, dict[str, Any] | None]:
    """Execute one workspace tool safely. Returns (result_text, change_info_or_None)."""
    try:
        if name == "project_overview":
            return build_project_overview(ws, max_chars=3600 if compact_budget else 5200), None

        if name == "list_files":
            subdir = str(args.get("subdir") or "").strip()
            base = ws.safe_path(subdir) if subdir else ws.root
            if not base.exists() or not base.is_dir():
                return f"ERROR: Directory not found: {subdir}", None
            entries = sorted(base.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
            lines = []
            for e in entries[:120]:
                rel = e.relative_to(ws.root).as_posix()
                lines.append(f"{rel}/" if e.is_dir() else f"{rel} ({e.stat().st_size} B)")
            return "\n".join(lines) or "(empty directory)", None

        if name == "read_file":
            rel = str(args.get("path") or "")
            data = ws.read_file(rel)
            all_lines = data["content"].splitlines()
            default_win = 119 if compact_budget else 199
            max_chars = 5200 if compact_budget else 9000
            s = max(1, int(args.get("start_line") or 1))
            e = min(len(all_lines), int(args.get("end_line") or (s + default_win)))
            numbered = [f"{i}: {all_lines[i - 1]}" for i in range(s, e + 1)]
            hdr = f"File: {data['path']} (lines {s}-{e} of {len(all_lines)})\n"
            return hdr + "\n".join(numbered)[:max_chars], None

        if name == "search_code":
            q = str(args.get("query") or "")
            hits = ws.search(q, max_hits=30)
            if not hits:
                return f"No matches for {q!r}.", None
            return "\n".join(f"{h['path']}:{h['line']}: {h['text']}" for h in hits), None

        if name == "repo_map":
            subdir = str(args.get("subdir") or "").strip()
            max_files = int(args.get("max_files") or 25)
            return build_repo_map(ws, subdir=subdir, max_files=max_files, max_chars=4600 if compact_budget else 7800), None

        if name == "find_symbols":
            q = str(args.get("query") or "").strip()
            exact = bool(args.get("exact", False))
            hits = symbols.search_workspace_symbols(ws, q, exact=exact, limit=40)
            if not hits:
                return f"No symbols matching {q!r}.", None
            return "\n".join(f"{h['path']}:{h['line']} [{h['kind']}] {h['name']}" for h in hits), None

        if name == "git_status":
            st = git_ops.get_status(ws)
            if not st.get("is_repo"):
                return "Workspace is not a Git repository.", None
            ab = ""
            if st.get("ahead"):
                ab += f" ahead={st['ahead']}"
            if st.get("behind"):
                ab += f" behind={st['behind']}"
            lines = [f"Branch: {st.get('branch', '?')}{ab} (total changes: {st.get('total_changes', 0)})"]
            if st.get("staged"):
                lines.append("Staged: " + ", ".join(f"{f['code']} {f['path']}" for f in st["staged"][:30]))
            if st.get("unstaged"):
                lines.append("Unstaged: " + ", ".join(f"{f['code']} {f['path']}" for f in st["unstaged"][:30]))
            if st.get("untracked"):
                lines.append("Untracked: " + ", ".join(f["path"] for f in st["untracked"][:30]))
            if st.get("total_changes", 0) == 0:
                lines.append("Working tree clean.")
            return "\n".join(lines), None

        if name == "git_diff":
            rel = str(args.get("path") or "").strip()
            staged = bool(args.get("staged", False))
            if rel:
                ws.safe_path(rel)
            d = git_ops.get_diff(ws, rel, staged=staged)
            raw = (d.get("raw") or "").strip()
            if not raw:
                return f"No {'staged ' if staged else ''}diff for {rel or 'workspace'}.", None
            hdr = f"Diff {d.get('path', rel or 'workspace')} (+{d.get('added', 0)}/-{d.get('removed', 0)}):\n"
            return hdr + raw[:7000], None

        if name == "edit_file":
            rel = str(args.get("path") or "")
            raw_target = args.get("target") if "target" in args else (args.get("old_text") if "old_text" in args else args.get("old_string"))
            raw_repl = args.get("replacement") if "replacement" in args else (args.get("new_text") if "new_text" in args else args.get("new_string"))
            target = str(raw_target or "").replace("\r\n", "\n")
            replacement = str(raw_repl or "").replace("\r\n", "\n")
            data = ws.read_file(rel)
            new_content, match_info = _apply_fuzzy_edit(data["content"], target, replacement)
            if new_content is None:
                return f"ERROR: {match_info} ({rel})", None
            res = ws.write_file_with_diff(rel, new_content)
            syn_msg, diags = _format_syntax_feedback(res["path"], new_content)
            if diags:
                res["diagnostics"] = diags
            match_tag = f" [{match_info}]" if match_info != "exact" else ""
            return f"OK: Edited {res['path']}{match_tag} (+{res['added']}/-{res['removed']}).{syn_msg}", res

        if name == "write_file":
            rel = str(args.get("path") or "")
            content = str(args.get("content") or "")
            res = ws.write_file_with_diff(rel, content)
            syn_msg, diags = _format_syntax_feedback(res["path"], content)
            if diags:
                res["diagnostics"] = diags
            return f"OK: Wrote {res['path']} (+{res['added']}/-{res['removed']}, {res['size']} bytes).{syn_msg}", res

        if name == "delete_file":
            rel = str(args.get("path") or "")
            res = ws.delete_file_with_undo(rel)
            return f"OK: Deleted {res['path']} (-{res['removed']} lines, undo_id={res['undo_id']}).", res

        if name == "run_terminal":
            cmd = str(args.get("command") or "").strip()
            if not cmd:
                return "ERROR: Empty command.", None
            danger = is_dangerous_command(cmd)
            if danger:
                return f"ERROR: {danger}", None
            rc, out, timed_out, cancelled = _run_cancellable_shell(ws, cmd, timeout=45, cancel_event=cancel_event)
            if cancelled:
                return "ERROR: Command cancelled by user.", None
            if timed_out:
                return "ERROR: Command timed out after 45s (process tree terminated).", None
            return f"exit_code={rc}\n{out[:5000]}", None

        return f"ERROR: Unknown tool {name}", None
    except Exception as exc:
        return f"ERROR: {exc}", None


def load_project_rules(ws: Workspace, max_chars: int = 1200) -> str:
    """Auto-load workspace custom AI instructions from `.picostudio.md` or `AGENTS.md` if present."""
    for fname in (".picostudio.md", "AGENTS.md"):
        fp = ws.root / fname
        if fp.is_file():
            try:
                txt = fp.read_text(encoding="utf-8", errors="replace").strip()
                if txt:
                    return f"\nProject rules ({fname}):\n{txt[:max_chars]}\n"
            except OSError:
                pass
    return ""


def extract_at_file_context(ws: Workspace, user_messages: list[dict[str, Any]], max_files: int = 3) -> str:
    """Resolve @path/to/file references in the latest user prompt and return safe file snippets."""
    if not user_messages:
        return ""
    last = user_messages[-1].get("content")
    if isinstance(last, list):
        text = " ".join(str(p.get("text") or "") for p in last if isinstance(p, dict) and p.get("type") == "text")
    else:
        text = str(last or "")
    refs = re.findall(r"@([A-Za-z0-9_.\-/\\]+\.[A-Za-z0-9_]+)", text)
    if not refs:
        return ""
    blocks: list[str] = []
    seen: set[str] = set()
    for raw_ref in refs:
        rel = raw_ref.replace("\\", "/").lstrip("/")
        if rel in seen:
            continue
        seen.add(rel)
        try:
            data = ws.read_file(rel)
            blocks.append(f"\nReferenced file `@{data['path']}`:\n```\n{data['content'][:2400]}\n```")
        except Exception:
            continue
        if len(blocks) >= max_files:
            break
    return "\n".join(blocks)


def run_agent_stream(
    arbiter: GPUArbiter,
    ws: Workspace,
    user_messages: list[dict[str, Any]],
    *,
    active_file: dict[str, str] | None = None,
    mode: str = "agent",
    max_steps: int = 16,
    auto_verify: bool = False,
    test_cmd: str | None = None,
    max_heal_rounds: int = 2,
    cancel_event: threading.Event | None = None,
    approval_policy: str = "auto",
    approval_fn: Any | None = None,
    veliq: VeliqBridge | None = None,
) -> Iterator[dict[str, Any]]:
    """
    Generator yielding structured IDE events:
      {"type": "status", "text": "..."}
      {"type": "metrics", "step": int, "max_steps": int, "est_ctx_tokens": int, "ctx_limit": int, "compacted": bool}
      {"type": "tool", "name": "...", "args": {...}}
      {"type": "approval_required", "approval_id": "...", "tool": "...", "title": "...", "command": "..."}
      {"type": "approval_resolved", "approval_id": "...", "approved": bool, "source": "..."}
      {"type": "tool_result", "name": "...", "summary": "..."}
      {"type": "file_changed", "path": "...", "added": N, "removed": M, "undo_id": "...", "diff": "...", "deleted": bool}
      {"type": "plan_ready", "plan": "..."}
      {"type": "verify", "passed": bool, "command": "...", "exit_code": int, "output": "...", "round": int}
      {"type": "turn_checkpoint", "undo_ids": [...], "files": [...], "count": int}
      {"type": "delta", "content": "..."}
      {"type": "done", "full_text": "..."}
      {"type": "error", "error": "..."}
    """
    url = f"http://{arbiter.llm_host}:{arbiter.llm_port}/v1/chat/completions"
    if veliq is not None:
        veliq.set_workspace(str(ws.root))
        veliq.set_status("working", f"{mode.capitalize()} ({arbiter.coding_model})")
    at_context = extract_at_file_context(ws, user_messages)
    project_rules = load_project_rules(ws)
    plan_ctx = int((arbiter.coding_plan or {}).get("ctx_size") or 0)
    is_inkling = "inkling" in (arbiter.coding_model or "").lower()
    ctx_limit = plan_ctx if plan_ctx >= 2048 else (16384 if is_inkling else 32768)
    sampling_extra: dict[str, Any] = {
        "temperature": 0.4 if is_inkling else 0.3,
        "top_p": 0.95 if is_inkling else 0.9,
        "min_p": 0.01 if is_inkling else 0.05,
        "cache_prompt": True,
    }
    if is_inkling:
        sampling_extra["reasoning_budget"] = 1536

    # 1) Fast mode: direct complete answer using snapshot (NO tools)
    if mode == "fast":
        snapshot = ws.project_context_snapshot(max_chars=2400)
        active_block = ""
        if active_file and active_file.get("path"):
            active_block = f"\nOpen file `{active_file['path']}`:\n```\n{(active_file.get('content') or '')[:2200]}\n```\n"
        fast_sys = (
            "You are PicoStudio, a concise local coding assistant. "
            "No tools in fast mode; ALL project context is below. "
            "Never say 'let me read files first'. Answer directly in the user's language.\n\n"
            f"{snapshot}{project_rules}{active_block}{at_context}"
        )
        conv_fast: list[dict[str, Any]] = [{"role": "system", "content": fast_sys}] + list(user_messages)
        yield {"type": "metrics", "step": 1, "max_steps": 1, "est_ctx_tokens": estimate_context_tokens(conv_fast), "ctx_limit": ctx_limit, "compacted": False}
        yield {"type": "status", "text": "Generating response with project context..."}
        use_prefill = is_inkling
        prefill = "### " if use_prefill else ""
        msgs_send = conv_fast + ([{"role": "assistant", "content": prefill}] if use_prefill else [])
        payload = {
            "model": arbiter.coding_model,
            "messages": msgs_send,
            "max_tokens": 1400,
            "stream": True,
            **sampling_extra,
        }
        req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers={"Content-Type": "application/json"})
        full = [prefill] if prefill else []
        if prefill:
            yield {"type": "delta", "content": prefill}
        try:
            with urllib.request.urlopen(req, timeout=360) as resp:
                for raw in resp:
                    if cancel_event is not None and cancel_event.is_set():
                        if veliq is not None:
                            veliq.set_status("idle", "Cancelled")
                        yield {"type": "status", "text": "Cancelled."}
                        yield {"type": "done", "full_text": "".join(full)}
                        return
                    ln = raw.decode("utf-8", errors="replace").strip()
                    if not ln.startswith("data:"):
                        continue
                    ds = ln[5:].strip()
                    if not ds or ds == "[DONE]":
                        continue
                    try:
                        ev = json.loads(ds)
                    except json.JSONDecodeError:
                        continue
                    ch = ev.get("choices") or []
                    if ch:
                        tok = (ch[0].get("delta") or {}).get("content")
                        if tok:
                            full.append(tok)
                            yield {"type": "delta", "content": tok}
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                body = exc.read().decode("utf-8", errors="replace").strip()[:240]
            except Exception:
                pass
            err_msg = f"HTTP {exc.code} {exc.reason}" + (f": {body}" if body else "")
            if veliq is not None:
                veliq.set_status("error", err_msg[:80])
            yield {"type": "error", "error": err_msg}
            return
        if veliq is not None:
            veliq.set_status("done", "Fast answer complete")
        yield {"type": "done", "full_text": "".join(full)}
        return

    # 2) Plan/Review Mode (read-only inspection) vs Full Agent v3 Mode (with optional Auto-Verify Self-Heal)
    is_plan_mode = (mode == "plan")
    tools_spec = READONLY_AGENT_TOOLS if is_plan_mode else AGENT_TOOLS
    allowed_names = READONLY_TOOL_NAMES if is_plan_mode else KNOWN_TOOL_NAMES
    effective_steps = min(max_steps, 10) if is_plan_mode else max_steps
    compact_budget = (ctx_limit <= 16384) or is_inkling

    # Keep messages[0] immutable across turns for 100% KV prefix caching; attach per-turn context to latest user msg
    active_hint = f"\n[Active editor file: `{active_file['path']}`]" if (active_file and active_file.get("path")) else ""
    review_rule = (
        " EVIDENCE RULE: Before claiming any bug, security flaw, hardcoded secret, or missing check, "
        "verify the real implementation with `search_code` or `read_file` — NEVER judge from an import, "
        "constant name, or struct declaration alone, and separate test code from production code."
    )
    if is_plan_mode:
        sys_prompt = (
            f"You are PicoStudio Planning & Review Agent v3. Workspace: `{ws.root.name}`. "
            "You are in READ-ONLY MODE. Do NOT modify files. "
            "Call `project_overview` FIRST for fast project orientation, then inspect 2-5 key files with `read_file`, `search_code`, `repo_map`, or `find_symbols`. "
            "Then stop calling tools and write a concrete, file-and-line-cited review or numbered multi-file plan in the user's language."
            f"{review_rule}{project_rules}"
        )
    else:
        sys_prompt = (
            f"You are PicoStudio Coding Agent v3. Workspace: `{ws.root.name}`. "
            "Call `project_overview` FIRST for project reviews/orientation, then `repo_map`, `find_symbols`, or `read_file` to inspect specific files. "
            "Use `edit_file` (preferred for targeted edits), `write_file`, `delete_file`, or `run_terminal` to implement and verify. "
            "If an edit reports `[SYNTAX ERROR]`, fix it immediately. Be concise and concrete; reply in the user's language."
            f"{review_rule}{project_rules}"
        )

    msgs_copy = [dict(m) for m in user_messages]
    turn_extra = (active_hint + at_context).strip()
    if turn_extra and msgs_copy and msgs_copy[-1].get("role") == "user":
        last_c = msgs_copy[-1].get("content")
        if isinstance(last_c, str):
            msgs_copy[-1]["content"] = last_c + "\n\n" + turn_extra
        elif isinstance(last_c, list):
            msgs_copy[-1]["content"] = list(last_c) + [{"type": "text", "text": "\n" + turn_extra}]

    conv: list[dict[str, Any]] = [{"role": "system", "content": sys_prompt}] + msgs_copy
    final_chunks: list[str] = []
    modified_files: list[str] = []
    turn_undo_ids: list[str] = []
    turn_touched_files: list[str] = []
    recent_call_sigs: list[str] = []
    heal_round = 0
    step = 0

    def _emit_checkpoint() -> dict[str, Any] | None:
        if not turn_undo_ids:
            return None
        return {
            "type": "turn_checkpoint",
            "undo_ids": list(turn_undo_ids),
            "files": sorted(set(turn_touched_files)),
            "count": len(turn_undo_ids),
        }

    while step < effective_steps + 1:
        if cancel_event is not None and cancel_event.is_set():
            if veliq is not None:
                veliq.set_status("idle", "Cancelled")
            yield {"type": "status", "text": "Cancelled."}
            cp = _emit_checkpoint()
            if cp:
                yield cp
            yield {"type": "done", "full_text": "".join(final_chunks)}
            return
        step += 1
        conv, did_compact = compact_conversation(conv, max_total_chars=int(ctx_limit * 4 * 0.72))
        est_toks = estimate_context_tokens(conv)
        force_final = (step > effective_steps) or (step >= 3 and est_toks >= int(ctx_limit * 0.78))
        if force_final:
            req_messages = list(conv) + [{
                "role": "user",
                "content": (
                    "Inspection steps are complete. Do not call any more tools; write your clear, concrete final "
                    "report/answer grounded in the real files and lines you read, in the user's language."
                ),
            }]
        else:
            req_messages = conv
        yield {
            "type": "metrics",
            "step": min(step, effective_steps),
            "max_steps": effective_steps,
            "est_ctx_tokens": est_toks,
            "ctx_limit": ctx_limit,
            "compacted": did_compact,
        }
        phase_lbl = "Writing final answer" if force_final else ("Drafting plan/review" if is_plan_mode else "Agent v3 thinking")
        yield {"type": "status", "text": f"{phase_lbl} (step {min(step, effective_steps)}/{effective_steps})..."}
        step_sampling = dict(sampling_extra)
        if "reasoning_budget" in step_sampling:
            if not force_final and step < effective_steps:
                step_sampling["reasoning_budget"] = min(int(step_sampling["reasoning_budget"]), 512)
            elif force_final:
                step_sampling["reasoning_budget"] = min(int(step_sampling["reasoning_budget"]), 768)
        payload: dict[str, Any] = {
            "model": arbiter.coding_model,
            "messages": req_messages,
            # Keep `tools` identical on force_final to preserve 100% KV-cache prefix (tool_choice='none' blocks tool calls)
            "tools": tools_spec,
            "tool_choice": "none" if force_final else "auto",
            "max_tokens": 2048 if compact_budget else 4096,
            "stream": True,
            **step_sampling,
        }
        req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers={"Content-Type": "application/json"})
        step_content: list[str] = []
        tool_calls_map: dict[int, dict[str, Any]] = {}
        tc_id_to_idx: dict[str, int] = {}
        r_toks = 0

        try:
            with urllib.request.urlopen(req, timeout=360) as resp:
                for raw in resp:
                    if cancel_event is not None and cancel_event.is_set():
                        if veliq is not None:
                            veliq.set_status("idle", "Cancelled")
                        yield {"type": "status", "text": "Cancelled."}
                        cp = _emit_checkpoint()
                        if cp:
                            yield cp
                        yield {"type": "done", "full_text": "".join(final_chunks)}
                        return
                    ln = raw.decode("utf-8", errors="replace").strip()
                    if not ln.startswith("data:"):
                        continue
                    ds = ln[5:].strip()
                    if not ds or ds == "[DONE]":
                        continue
                    try:
                        ev = json.loads(ds)
                    except json.JSONDecodeError:
                        continue
                    ch = ev.get("choices") or []
                    if not ch:
                        continue
                    delta = ch[0].get("delta") or {}
                    if delta.get("reasoning_content"):
                        r_toks += 1
                        if r_toks % 15 == 1:
                            yield {"type": "status", "text": f"{phase_lbl} (step {step}/{effective_steps} · {r_toks} tok)..."}
                    if delta.get("content"):
                        step_content.append(delta["content"])
                        final_chunks.append(delta["content"])
                        yield {"type": "delta", "content": delta["content"]}
                    for tc in delta.get("tool_calls") or []:
                        if "index" in tc and tc["index"] is not None:
                            idx = int(tc["index"])
                        elif tc.get("id") and tc["id"] in tc_id_to_idx:
                            idx = tc_id_to_idx[tc["id"]]
                        elif tc.get("id"):
                            idx = len(tool_calls_map)
                            tc_id_to_idx[tc["id"]] = idx
                        else:
                            idx = max(tool_calls_map.keys(), default=0)
                        entry = tool_calls_map.setdefault(
                            idx,
                            {"id": tc.get("id") or f"call_{step}_{idx}", "type": "function", "function": {"name": "", "arguments": ""}},
                        )
                        if tc.get("id"):
                            entry["id"] = tc["id"]
                            tc_id_to_idx[tc["id"]] = idx
                        fn = tc.get("function") or {}
                        if fn.get("name"):
                            entry["function"]["name"] += fn["name"]
                        if fn.get("arguments"):
                            entry["function"]["arguments"] += fn["arguments"]
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                body = exc.read().decode("utf-8", errors="replace").strip()[:240]
            except Exception:
                pass
            err_msg = f"HTTP {exc.code} {exc.reason}" + (f": {body}" if body else "")
            if veliq is not None:
                veliq.set_status("error", err_msg[:80])
            yield {"type": "error", "error": err_msg}
            return

        if force_final:
            if veliq is not None:
                veliq.set_status("done", f"{len(turn_touched_files)} edits · step {step}")
            if is_plan_mode:
                plan_txt = "".join(final_chunks).strip()
                yield {"type": "plan_ready", "plan": plan_txt}
                yield {"type": "done", "full_text": plan_txt}
                return
            cp = _emit_checkpoint()
            if cp:
                yield cp
            yield {"type": "done", "full_text": "".join(final_chunks)}
            return

        if not tool_calls_map:
            fb_calls = _extract_fallback_tool_calls("".join(step_content), step, allowed=allowed_names)
            if not fb_calls:
                # Plan Mode finishes with an interactive Approval Card
                if is_plan_mode:
                    if veliq is not None:
                        veliq.set_status("done", "Plan ready")
                    plan_txt = "".join(final_chunks).strip()
                    yield {"type": "plan_ready", "plan": plan_txt}
                    yield {"type": "done", "full_text": plan_txt}
                    return

                # Agent Mode Auto-Verify & Self-Heal Loop!
                if auto_verify and modified_files:
                    heal_round += 1
                    if veliq is not None:
                        veliq.set_status("working", f"Running tests (round {heal_round})")
                    yield {"type": "status", "text": f"Running auto-tests (round {heal_round})..."}
                    vres = run_workspace_tests(ws, custom_cmd=test_cmd, cancel_event=cancel_event)
                    if vres["ran"]:
                        yield {
                            "type": "verify",
                            "passed": vres["passed"],
                            "command": vres["command"],
                            "exit_code": vres["exit_code"],
                            "output": vres["output"],
                            "round": heal_round,
                        }
                        if not vres["passed"] and heal_round <= max_heal_rounds and not (cancel_event and cancel_event.is_set()):
                            conv.append({"role": "assistant", "content": "".join(step_content)})
                            conv.append({
                                "role": "user",
                                "content": (
                                    f"Automated test command `{vres['command']}` FAILED (exit_code={vres['exit_code']}):\n"
                                    f"```\n{vres['output'][-2200:]}\n```\n"
                                    "Inspect the failure, fix it with `edit_file` or `write_file`, and summarize."
                                ),
                            })
                            modified_files.clear()
                            effective_steps = max(effective_steps, step + 4)
                            yield {"type": "status", "text": f"Tests failed — agent self-healing (round {heal_round}/{max_heal_rounds})..."}
                            continue

                if veliq is not None:
                    veliq.set_status("done", f"{len(turn_touched_files)} edits")
                cp = _emit_checkpoint()
                if cp:
                    yield cp
                yield {"type": "done", "full_text": "".join(final_chunks)}
                return
            tool_calls = fb_calls
        else:
            tool_calls = [tool_calls_map[k] for k in sorted(tool_calls_map)]

        conv.append({
            "role": "assistant",
            "content": "".join(step_content) or None,
            "tool_calls": tool_calls,
        })
        n_calls = max(1, len(tool_calls))
        step_char_budget = 6400 if compact_budget else 11000
        per_call_cap = max(2200, step_char_budget // n_calls) if n_calls > 1 else 0

        for tc in tool_calls:
            if cancel_event is not None and cancel_event.is_set():
                break
            fn_name = tc["function"]["name"]
            raw_args = tc["function"]["arguments"]
            parse_err = None
            try:
                parsed_args = json.loads(raw_args) if raw_args else {}
                if not isinstance(parsed_args, dict):
                    raise ValueError("Tool arguments must be a JSON object")
            except Exception as exc:
                parsed_args = {}
                parse_err = str(exc)

            sig = f"{fn_name}:{json.dumps(parsed_args, sort_keys=True, ensure_ascii=False)}"
            is_dup_loop = (
                not parse_err
                and len(recent_call_sigs) >= 2
                and recent_call_sigs[-1] == sig
                and recent_call_sigs[-2] == sig
            )
            is_osc_loop = (
                not parse_err
                and len(recent_call_sigs) >= 4
                and recent_call_sigs[-2] == sig
                and recent_call_sigs[-4] == sig
                and recent_call_sigs[-1] == recent_call_sigs[-3]
            )
            recent_call_sigs.append(sig)
            if len(recent_call_sigs) > 8:
                recent_call_sigs.pop(0)

            if parse_err:
                result_text = f"ERROR: Tool '{fn_name}' JSON arguments were invalid or truncated ({parse_err}). Retry with valid JSON or write one file at a time."
                change_info = None
            elif is_plan_mode and fn_name not in READONLY_TOOL_NAMES:
                result_text = f"ERROR: '{fn_name}' is blocked in Plan Mode. Use read-only tools only."
                change_info = None
            elif is_dup_loop or is_osc_loop:
                kind_lbl = "Repeated identical call" if is_dup_loop else "Repeated identical call (oscillating loop)"
                result_text = (
                    f"ERROR: {kind_lbl} to '{fn_name}' detected. "
                    "Do not repeat the same call; use the information already gathered, try another tool, or finish."
                )
                change_info = None
            else:
                yield {"type": "tool", "name": fn_name, "args": parsed_args}
                needs_approval = (
                    approval_policy == "ask"
                    and approval_fn is not None
                    and fn_name in ("run_terminal", "delete_file")
                )
                approved = True
                if needs_approval:
                    aid = f"apr_{uuid.uuid4().hex[:8]}"
                    detail = str(parsed_args.get("command") or parsed_args.get("path") or "")
                    title = f"PicoStudio: {fn_name}"
                    if veliq is not None:
                        veliq.set_status("needs_approval", f"{fn_name}: {detail[:56]}")
                    yield {
                        "type": "approval_required",
                        "approval_id": aid,
                        "tool": fn_name,
                        "title": title,
                        "command": detail,
                    }
                    approved, src = approval_fn(aid, fn_name, title, detail, cancel_event)
                    yield {
                        "type": "approval_resolved",
                        "approval_id": aid,
                        "approved": bool(approved),
                        "source": src,
                    }
                    if veliq is not None:
                        veliq.set_status("working", f"{fn_name} ({'approved' if approved else 'denied'})")
                elif veliq is not None:
                    hint = str(parsed_args.get("path") or parsed_args.get("command") or parsed_args.get("query") or "")[:48]
                    veliq.set_status("working", f"{fn_name}({hint})" if hint else fn_name)

                if not approved:
                    result_text = f"ERROR: User denied execution of '{fn_name}'. Do not repeat it; adjust your approach or ask the user."
                    change_info = None
                else:
                    result_text, change_info = execute_tool(
                        ws, fn_name, parsed_args, compact_budget=compact_budget, cancel_event=cancel_event
                    )
                    if per_call_cap and fn_name in READONLY_TOOL_NAMES and len(result_text) > per_call_cap:
                        result_text = (
                            result_text[:per_call_cap].rstrip()
                            + "\n... [trimmed for parallel step budget; call read_file(start_line, end_line) for more]"
                        )

            if change_info:
                modified_files.append(change_info["path"])
                turn_touched_files.append(change_info["path"])
                if change_info.get("undo_id"):
                    turn_undo_ids.append(change_info["undo_id"])
                yield {
                    "type": "file_changed",
                    "path": change_info["path"],
                    "added": change_info["added"],
                    "removed": change_info["removed"],
                    "undo_id": change_info["undo_id"],
                    "diff": change_info["diff"],
                    "deleted": bool(change_info.get("deleted", False)),
                }
            first_ln = result_text.splitlines()[0][:120] if result_text else "OK"
            if "[SYNTAX ERROR]" in result_text:
                first_ln = first_ln[:70] + " ⚠ SYNTAX ERROR"
            yield {"type": "tool_result", "name": fn_name, "summary": first_ln}
            conv.append({
                "role": "tool",
                "tool_call_id": tc["id"],
                "content": result_text,
            })

    if veliq is not None:
        veliq.set_status("done", f"{len(turn_touched_files)} edits")
    if is_plan_mode:
        plan_txt = "".join(final_chunks).strip()
        yield {"type": "plan_ready", "plan": plan_txt}
    else:
        cp = _emit_checkpoint()
        if cp:
            yield cp
    yield {"type": "done", "full_text": "".join(final_chunks)}
