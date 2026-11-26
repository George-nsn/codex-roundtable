"""Codex app-server runner for interactive approvals.

The regular `codex exec` runner is intentionally non-interactive. This module is
used only for personas that opt into human approval. It keeps the same thread
semantics while forwarding command/file-change approval requests to the web UI.
"""
from __future__ import annotations

import json
import os
import queue
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

try:
    import psutil
except Exception:  # pragma: no cover - psutil is optional
    psutil = None


@dataclass
class AppServerResult:
    thread_id: Optional[str] = None
    text: str = ""
    usage: dict[str, Any] = field(default_factory=dict)
    events: list[dict[str, Any]] = field(default_factory=list)
    error: Optional[str] = None
    stderr: str = ""
    duration: float = 0.0
    exit_code: Optional[int] = None
    stopped: bool = False
    timed_out: bool = False


def _truncate(value: Any, limit: int) -> str:
    text = "" if value is None else str(value)
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n… [已截断 {len(text) - limit} 字符]"


def _sandbox_policy(sandbox: str, workspace: Path) -> dict[str, Any]:
    if sandbox == "danger-full-access":
        return {"type": "dangerFullAccess"}
    if sandbox == "read-only":
        return {"type": "readOnly", "networkAccess": False}
    return {
        "type": "workspaceWrite",
        "writableRoots": [str(workspace)],
        "networkAccess": False,
        "excludeTmpdirEnvVar": False,
        "excludeSlashTmp": False,
    }


def _suspend_process_tree(pid: int) -> None:
    if psutil is None:
        return
    try:
        parent = psutil.Process(pid)
        for proc in parent.children(recursive=True) + [parent]:
            try:
                proc.suspend()
            except Exception:
                pass
    except Exception:
        pass


def _resume_process_tree(pid: int) -> None:
    if psutil is None:
        return
    try:
        parent = psutil.Process(pid)
        for proc in [parent] + parent.children(recursive=True):
            try:
                proc.resume()
            except Exception:
                pass
    except Exception:
        pass


def _kill_process_tree(proc: subprocess.Popen[str], creationflags: int) -> None:
    if proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=creationflags,
                timeout=8,
            )
        else:
            proc.terminate()
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _approval_payload(method: str, params: dict[str, Any]) -> dict[str, Any]:
    if method == "item/commandExecution/requestApproval":
        return {
            "kind": "command",
            "reason": params.get("reason") or "",
            "command": _truncate(params.get("command") or "", 5000),
            "cwd": params.get("cwd") or "",
            "available_decisions": params.get("availableDecisions") or ["accept", "decline", "cancel"],
        }
    if method == "item/fileChange/requestApproval":
        return {
            "kind": "file_change",
            "reason": params.get("reason") or "",
            "command": "",
            "cwd": "",
            "grant_root": params.get("grantRoot") or "",
            "available_decisions": ["accept", "acceptForSession", "decline", "cancel"],
        }
    if method == "item/permissions/requestApproval":
        return {
            "kind": "permissions",
            "reason": params.get("reason") or "",
            "command": "",
            "cwd": params.get("cwd") or "",
            "permissions": params.get("permissions") or {},
            "available_decisions": ["accept", "decline"],
        }
    return {
        "kind": "unknown",
        "reason": "Codex 请求额外权限或输入。",
        "command": "",
        "cwd": params.get("cwd") or "",
        "available_decisions": ["decline"],
    }


def _normalize_approval_decision(decision: str, available: Any) -> str:
    string_decisions = {
        item
        for item in (available or [])
        if isinstance(item, str)
    }
    if decision in string_decisions:
        return decision
    if decision == "acceptForSession" and "accept" in string_decisions:
        return "accept"
    if decision == "decline" and "cancel" in string_decisions:
        return "cancel"
    if "cancel" in string_decisions:
        return "cancel"
    if "decline" in string_decisions:
        return "decline"
    return decision


def run_app_server_turn(
    prompt: str,
    persona: dict[str, Any],
    mode: str,
    resume_thread_id: Optional[str],
    workspace: Path,
    sandbox: str,
    settings: dict[str, Any],
    on_event: Callable[[dict[str, Any]], None],
    stop_event: threading.Event,
    pause_event: Optional[threading.Event] = None,
    approval_callback: Optional[Callable[[dict[str, Any]], Optional[str]]] = None,
) -> AppServerResult:
    result = AppServerResult()
    started = time.monotonic()
    pause_event = pause_event or threading.Event()
    codex_bin = settings.get("codex_bin") or "codex"
    timeout = float(settings.get("turn_timeout") or 300)
    max_tool_output = int(settings.get("max_tool_output") or 6000)
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0

    env = os.environ.copy()
    env["CODEX_HOME"] = settings["codex_home"]
    env.setdefault("HOME", str(Path.home()))
    if os.name == "nt":
        env.setdefault("USERPROFILE", str(Path.home()))
    env["PYTHONIOENCODING"] = "utf-8"
    env["NO_COLOR"] = "1"

    try:
        proc = subprocess.Popen(
            [codex_bin, "app-server", "--listen", "stdio://"],
            cwd=str(workspace),
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=creationflags,
        )
    except FileNotFoundError:
        result.error = f"找不到 Codex 可执行文件：{codex_bin}。请在设置里填写 codex.exe 的完整路径。"
        return result
    except Exception as exc:
        result.error = f"启动 Codex app-server 失败：{exc}"
        return result

    messages: queue.Queue[Optional[dict[str, Any]]] = queue.Queue()
    stderr_lines: list[str] = []
    write_lock = threading.Lock()
    request_id = 0
    final_text = ""
    usage: dict[str, Any] = {}
    turn_completed = False
    thread_id = resume_thread_id

    def send(payload: dict[str, Any]) -> None:
        if not proc.stdin:
            raise RuntimeError("Codex app-server 输入通道不可用")
        line = json.dumps(payload, ensure_ascii=False) + "\n"
        with write_lock:
            proc.stdin.write(line)
            proc.stdin.flush()

    def read_stdout() -> None:
        try:
            if proc.stdout:
                for line in proc.stdout:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        value = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(value, dict):
                        messages.put(value)
        finally:
            messages.put(None)

    def read_stderr() -> None:
        try:
            if proc.stderr:
                for line in proc.stderr:
                    line = line.rstrip()
                    if line:
                        stderr_lines.append(line)
                        if len(stderr_lines) > 200:
                            del stderr_lines[:50]
        except Exception:
            pass

    stdout_thread = threading.Thread(target=read_stdout, daemon=True)
    stderr_thread = threading.Thread(target=read_stderr, daemon=True)
    stdout_thread.start()
    stderr_thread.start()

    def next_rpc_id() -> int:
        nonlocal request_id
        request_id += 1
        return request_id

    def handle_approval(method: str, params: dict[str, Any], rpc_id: Any) -> None:
        payload = _approval_payload(method, params)
        decision = "decline"
        if approval_callback is not None:
            try:
                decision = str(approval_callback(payload) or "decline")
            except Exception:
                decision = "cancel"
        if method == "item/permissions/requestApproval":
            if decision == "accept":
                requested = params.get("permissions") or {}
                permissions = {k: v for k, v in requested.items() if v is not None}
                response = {"permissions": permissions, "scope": "turn"}
                send({"jsonrpc": "2.0", "id": rpc_id, "result": response})
                on_event({"type": "thinking", "text": "已允许本次额外权限请求。"})
            else:
                send(
                    {
                        "jsonrpc": "2.0",
                        "id": rpc_id,
                        "error": {"code": -32001, "message": "User declined the permission request."},
                    }
                )
                on_event({"type": "thinking", "text": "已拒绝额外权限请求。"})
            return
        if method in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval"):
            decision = _normalize_approval_decision(
                decision,
                payload.get("available_decisions") or [],
            )
            send({"jsonrpc": "2.0", "id": rpc_id, "result": {"decision": decision}})
            label = {
                "accept": "已允许本次操作。",
                "acceptForSession": "已允许本会话后续同类操作。",
                "decline": "已拒绝本次操作。",
                "cancel": "已取消本次操作。",
            }.get(decision, "已拒绝本次操作。")
            on_event({"type": "thinking", "text": label})
            return
        send(
            {
                "jsonrpc": "2.0",
                "id": rpc_id,
                "error": {"code": -32601, "message": "Unsupported client approval request."},
            }
        )

    def process_message(message: dict[str, Any]) -> bool:
        nonlocal final_text, usage, turn_completed, thread_id
        method = message.get("method")
        rpc_id = message.get("id")
        if method and rpc_id is not None:
            handle_approval(method, message.get("params") or {}, rpc_id)
            return False
        if not method:
            return False

        params = message.get("params") or {}
        if method == "thread/started":
            thread = params.get("thread") or {}
            if thread.get("id"):
                thread_id = thread["id"]
                on_event({"type": "thread", "thread_id": thread_id})
        elif method == "turn/started":
            on_event({"type": "turn_started"})
        elif method in ("item/started", "item/completed"):
            item = params.get("item") or {}
            if not isinstance(item, dict):
                return False
            completed = method == "item/completed"
            item_type = item.get("type")
            if item_type == "agentMessage" and completed:
                text = str(item.get("text") or "")
                phase = str(item.get("phase") or "")
                if text and (phase == "final_answer" or not final_text):
                    final_text = text
                on_event({"type": "assistant_text", "text": final_text or text})
            elif item_type == "commandExecution":
                tool = {
                    "kind": "command",
                    "id": item.get("id"),
                    "status": item.get("status"),
                    "command": _truncate(item.get("command"), 2500),
                    "output": _truncate(item.get("aggregatedOutput"), max_tool_output),
                    "exit_code": item.get("exitCode"),
                }
                result.events.append({"type": "tool", "tool": tool})
                on_event({"type": "tool", "tool": tool})
            elif item_type == "fileChange":
                changes = item.get("changes") or []
                tool = {
                    "kind": "file",
                    "id": item.get("id"),
                    "status": item.get("status"),
                    "changes": changes,
                    "summary": _truncate(changes or "文件变更", max_tool_output),
                }
                result.events.append({"type": "tool", "tool": tool})
                on_event({"type": "tool", "tool": tool})
            elif item_type == "mcpToolCall":
                tool = {
                    "kind": "mcp",
                    "id": item.get("id"),
                    "status": item.get("status"),
                    "summary": _truncate(item.get("tool") or item.get("server") or "MCP 工具", 500),
                    "output": _truncate(item.get("result") or item.get("arguments"), max_tool_output),
                }
                result.events.append({"type": "tool", "tool": tool})
                on_event({"type": "tool", "tool": tool})
            elif item_type == "webSearch":
                tool = {
                    "kind": "search",
                    "id": item.get("id"),
                    "status": "completed" if completed else "inProgress",
                    "summary": _truncate(item.get("query") or "网页搜索", 800),
                    "output": _truncate(item.get("results"), max_tool_output),
                }
                result.events.append({"type": "tool", "tool": tool})
                on_event({"type": "tool", "tool": tool})
            elif item_type == "reasoning" and completed:
                text = "\n".join(item.get("summary") or []) or "\n".join(item.get("content") or [])
                if text:
                    on_event({"type": "thinking", "text": _truncate(text, 2000)})
        elif method == "item/agentMessage/delta":
            delta = str(params.get("delta") or "")
            if delta:
                final_text += delta
                on_event({"type": "assistant_text", "text": final_text})
        elif method == "thread/tokenUsage/updated":
            token_usage = params.get("tokenUsage") or {}
            last = token_usage.get("last") or {}
            usage = {
                "total_tokens": last.get("totalTokens", 0),
                "input_tokens": last.get("inputTokens", 0),
                "cached_input_tokens": last.get("cachedInputTokens", 0),
                "cache_write_input_tokens": last.get("cacheWriteInputTokens", 0),
                "output_tokens": last.get("outputTokens", 0),
                "reasoning_output_tokens": last.get("reasoningOutputTokens", 0),
            }
            on_event({"type": "usage", "usage": usage})
        elif method == "turn/completed":
            turn = params.get("turn") or {}
            status = str(turn.get("status") or "")
            if not final_text:
                for item in turn.get("items") or []:
                    if isinstance(item, dict) and item.get("type") == "agentMessage":
                        text = str(item.get("text") or "")
                        if text:
                            final_text = text
            if status == "failed":
                error = turn.get("error") or {}
                result.error = _truncate(error.get("message") or "Codex turn failed.", 2000)
            elif status == "interrupted":
                result.stopped = True
            turn_completed = True
            return True
        elif method == "error":
            error = params.get("error") or {}
            if not params.get("willRetry"):
                result.error = _truncate(error.get("message") or "Codex app-server 错误。", 2000)
                on_event({"type": "error", "message": result.error})
        return False

    def request(method_name: str, params: dict[str, Any], request_timeout: float = 30.0) -> dict[str, Any]:
        rpc_id = next_rpc_id()
        send({"jsonrpc": "2.0", "id": rpc_id, "method": method_name, "params": params})
        deadline = time.monotonic() + request_timeout
        while time.monotonic() < deadline:
            if result.stopped or result.timed_out:
                raise RuntimeError("Codex app-server 已停止。")
            try:
                message = messages.get(timeout=0.25)
            except queue.Empty:
                continue
            if message is None:
                raise RuntimeError("Codex app-server 提前退出。")
            if message.get("id") == rpc_id and not message.get("method"):
                if message.get("error"):
                    error = message.get("error") or {}
                    raise RuntimeError(error.get("message") or "Codex app-server 请求失败。")
                return message.get("result") or {}
            process_message(message)
        raise RuntimeError(f"Codex app-server 请求超时：{method_name}")

    deadline = started + timeout
    suspend_state = {"suspended": False, "paused_at": 0.0}

    def watch() -> None:
        nonlocal deadline
        while proc.poll() is None:
            if pause_event.is_set():
                if not suspend_state["suspended"]:
                    _suspend_process_tree(proc.pid)
                    suspend_state["suspended"] = True
                    suspend_state["paused_at"] = time.monotonic()
                time.sleep(0.2)
                continue
            if suspend_state["suspended"]:
                _resume_process_tree(proc.pid)
                suspend_state["suspended"] = False
                if suspend_state["paused_at"]:
                    deadline += time.monotonic() - suspend_state["paused_at"]
                    suspend_state["paused_at"] = 0.0
            if stop_event.is_set():
                result.stopped = True
                _kill_process_tree(proc, creationflags)
                return
            if time.monotonic() > deadline:
                result.timed_out = True
                _kill_process_tree(proc, creationflags)
                return
            time.sleep(0.25)

    watch_thread = threading.Thread(target=watch, daemon=True)
    watch_thread.start()

    try:
        request(
            "initialize",
            {
                "clientInfo": {
                    "name": "codex-roundtable",
                    "title": "Codex Roundtable",
                    "version": "1.0.0",
                },
                "capabilities": {
                    "experimentalApi": True,
                    "requestAttestation": False,
                    "requiredHumanApproval": True,
                },
            },
        )

        thread_params: dict[str, Any] = {
            "cwd": str(workspace),
            "sandbox": sandbox,
            "approvalPolicy": "on-request",
            "approvalsReviewer": "user",
        }
        model = str(persona.get("model") or settings.get("default_model") or "").strip()
        if model:
            thread_params["model"] = model

        if resume_thread_id:
            resumed = request(
                "thread/resume",
                {"threadId": resume_thread_id, **thread_params},
            )
            thread = resumed.get("thread") or {}
        else:
            started_thread = request("thread/start", thread_params)
            thread = started_thread.get("thread") or {}
        thread_id = thread.get("id") or thread_id
        if thread_id:
            result.thread_id = thread_id
            on_event({"type": "thread", "thread_id": thread_id})

        turn_params: dict[str, Any] = {
            "threadId": thread_id,
            "input": [{"type": "text", "text": prompt, "text_elements": []}],
            "cwd": str(workspace),
            "approvalPolicy": "on-request",
            "approvalsReviewer": "user",
            "sandboxPolicy": _sandbox_policy(sandbox, workspace),
        }
        if model:
            turn_params["model"] = model
        reasoning_effort = str(persona.get("reasoning_effort") or "").strip()
        if reasoning_effort:
            turn_params["effort"] = reasoning_effort
        request("turn/start", turn_params)

        while not turn_completed:
            if result.stopped or result.timed_out:
                break
            try:
                message = messages.get(timeout=0.25)
            except queue.Empty:
                continue
            if message is None:
                break
            if process_message(message):
                break
    except Exception as exc:
        result.error = _truncate(str(exc), 2000)
    finally:
        if suspend_state["suspended"]:
            _resume_process_tree(proc.pid)
            suspend_state["suspended"] = False
        try:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=5)
        except Exception:
            _kill_process_tree(proc, creationflags)
        for thread in (stdout_thread, stderr_thread, watch_thread):
            try:
                thread.join(timeout=2)
            except Exception:
                pass

    result.duration = round(time.monotonic() - started, 2)
    result.stderr = "\n".join(stderr_lines[-40:])
    result.text = (final_text or "").strip()
    result.usage = usage
    try:
        result.exit_code = proc.poll()
    except Exception:
        result.exit_code = None
    if result.stopped:
        result.error = "已停止。"
    elif result.timed_out:
        result.error = f"执行超时（>{int(timeout)} 秒）。"
    elif not result.text and not result.error:
        detail = "\n".join(result.stderr.strip().splitlines()[-8:])
        result.error = "Codex 没有返回文本。" + (f"\n{detail}" if detail else "")
    return result
