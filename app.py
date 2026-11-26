from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import threading
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import Body, FastAPI, HTTPException, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from engine import EventBus, RoundtableEngine, StateStore
from gemini_support import cached_gemini_modes, discover_gemini_modes, gemini_status
from model_catalog import read_codex_models


BASE_DIR = Path(__file__).resolve().parent
WEB_DIR = BASE_DIR / "web"
store = StateStore()
bus = EventBus()
engine = RoundtableEngine(store, bus)


@asynccontextmanager
async def lifespan(_: FastAPI):
    bus.bind(asyncio.get_running_loop())
    yield


app = FastAPI(title="Codex Roundtable", version="1.0.0", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")


def fail(exc: Exception) -> None:
    text = str(exc)
    if isinstance(exc, KeyError):
        raise HTTPException(status_code=404, detail=text)
    if isinstance(exc, RuntimeError):
        raise HTTPException(status_code=409, detail=text)
    if isinstance(exc, ValueError):
        raise HTTPException(status_code=400, detail=text)
    raise HTTPException(status_code=500, detail=text)


def state_changed() -> None:
    bus.publish({"type": "state.changed"})


_PICK_LOCK = threading.Lock()


def pick_directory(initial: str = "") -> str:
    script = r"""
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Add-Type -AssemblyName System.Windows.Forms
$dialog = New-Object System.Windows.Forms.FolderBrowserDialog
$dialog.Description = "选择这个圆桌使用的工作区"
$dialog.ShowNewFolderButton = $true
if ($env:ROUNDTABLE_PICK_INITIAL -and (Test-Path -LiteralPath $env:ROUNDTABLE_PICK_INITIAL)) {
  $dialog.SelectedPath = $env:ROUNDTABLE_PICK_INITIAL
}
$owner = New-Object System.Windows.Forms.Form
$owner.TopMost = $true
$result = $dialog.ShowDialog($owner)
if ($result -eq [System.Windows.Forms.DialogResult]::OK) {
  [Console]::Out.Write($dialog.SelectedPath)
}
$owner.Dispose()
"""
    env = os.environ.copy()
    env["ROUNDTABLE_PICK_INITIAL"] = initial or ""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    with _PICK_LOCK:
        completed = subprocess.run(
            ["powershell", "-NoProfile", "-STA", "-Command", script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=300,
            creationflags=flags,
        )
    if completed.returncode != 0:
        raise RuntimeError((completed.stderr or "无法打开文件夹选择器").strip()[:500])
    return completed.stdout.strip()


def export_markdown(conv: dict[str, Any], personas: dict[str, dict[str, Any]]) -> str:
    title = conv.get("title") or "未命名圆桌"
    topic = conv.get("topic") or ""
    lines: list[str] = [
        f"# {title}",
        "",
        f"> 主题：{topic}",
        f"> 工作区：{conv.get('workspace') or '全局默认'}",
        f"> 导出时间：{datetime.now().astimezone().isoformat(timespec='seconds')}",
        "",
        "## 参与者",
        "",
    ]
    for pid in conv.get("participant_ids", []):
        persona = personas.get(pid)
        if persona:
            lines.append(f"- {persona.get('emoji', '')} **{persona.get('name', 'AI')}**：{persona.get('role', '')}")
    subagents = conv.get("subagents") or []
    if subagents:
        lines += ["", "## 子代理", ""]
        for sub in subagents:
            lines.append(f"- **{sub.get('name', '子代理')}**（{sub.get('status', '')}）")
            lines.append(f"  - 父代理：{sub.get('parent_name', '')}")
            lines.append(f"  - 任务：{sub.get('task', '')}")
            if sub.get("result"):
                lines.append(f"  - 结果：{str(sub.get('result'))[:500]}")
            if sub.get("error"):
                lines.append(f"  - 错误：{sub.get('error')}")
        lines.append("")

    lines += ["", "## 对话记录", ""]

    for msg in conv.get("messages", []):
        role = msg.get("role")
        meta = msg.get("meta") or {}
        if role == "user":
            heading = "用户"
        elif role == "assistant":
            heading = msg.get("name") or "AI"
        else:
            heading = "系统"
        lines.append(f"### {heading}")
        bits = []
        if msg.get("created_at"):
            bits.append(msg["created_at"])
        if meta.get("mode"):
            bits.append("WORK" if meta["mode"] == "work" else "CHAT")
        if meta.get("model"):
            bits.append(f"模型：{meta['model']}")
        if meta.get("duration"):
            bits.append(f"耗时：{meta['duration']}s")
        usage = meta.get("usage") or {}
        if usage.get("input_tokens") or usage.get("output_tokens"):
            bits.append(f"Token：{usage.get('input_tokens', 0)} in / {usage.get('output_tokens', 0)} out")
        if bits:
            lines += ["", " · ".join(str(x) for x in bits)]
        lines.append("")
        content = (msg.get("content") or "").strip()
        if content:
            lines.append(content)
        for tool in meta.get("events") or []:
            kind = tool.get("kind") or "tool"
            status = tool.get("status") or ""
            exit_code = tool.get("exit_code")
            title_bits = [f"工具调用：{kind}"]
            if status:
                title_bits.append(status)
            if exit_code is not None:
                title_bits.append(f"exit {exit_code}")
            lines += ["", f"<details><summary>{' · '.join(title_bits)}</summary>", ""]
            command = tool.get("command")
            if command:
                lines += ["```powershell", str(command), "```", ""]
            output = tool.get("output") or tool.get("summary")
            if output:
                lines += ["```text", str(output), "```", ""]
            lines += ["</details>", ""]
        if meta.get("error"):
            lines += ["", f"> 错误：{meta['error']}", ""]
        lines.append("---")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def safe_filename(value: str, fallback: str) -> str:
    text = re.sub(r'[\\/:*?"<>|]+', "-", (value or "").strip())
    text = re.sub(r"\s+", " ", text).strip(" .-")
    return (text or fallback)[:80]


def export_response(content: str, filename: str, media_type: str) -> Response:
    ascii_name = "roundtable-export" + (".json" if "json" in media_type else ".md")
    headers = {
        "Content-Disposition": f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(filename)}"
    }
    return Response(content=content, media_type=media_type, headers=headers)

@app.get("/")
def index() -> FileResponse:
    return FileResponse(WEB_DIR / "index.html")


@app.get("/favicon.ico")
def favicon() -> Response:
    return Response(status_code=204)


@app.get("/api/health")
def health() -> dict[str, Any]:
    return {"ok": True, "service": "codex-roundtable"}


@app.get("/api/models")
def models() -> dict[str, Any]:
    return read_codex_models(store.settings())


@app.get("/api/gemini/status")
def gemini_account_status() -> dict[str, Any]:
    return gemini_status()


@app.post("/api/gemini/login")
def gemini_login_start() -> dict[str, Any]:
    return engine.gemini_login.start()


@app.get("/api/gemini/login/status")
def gemini_login_status() -> dict[str, Any]:
    return engine.gemini_login.status()


@app.post("/api/gemini/login/cancel")
def gemini_login_cancel() -> dict[str, Any]:
    return engine.gemini_login.cancel()


@app.get("/api/gemini/modes")
def gemini_modes() -> dict[str, Any]:
    return cached_gemini_modes()


@app.post("/api/gemini/modes/refresh")
def gemini_modes_refresh() -> dict[str, Any]:
    try:
        payload = discover_gemini_modes(store.settings())
        if payload.get("error") and not payload.get("modes"):
            raise RuntimeError(payload["error"])
        state_changed()
        return payload
    except Exception as exc:
        fail(exc)
        raise


@app.get("/api/bootstrap")
def bootstrap() -> dict[str, Any]:
    return engine.bootstrap()


@app.patch("/api/settings")
def update_settings(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    settings = store.update_settings(payload)
    state_changed()
    return {"ok": True, "settings": settings}

def _memory_conv(conv_id: str) -> dict[str, Any]:
    conv = store.get_conversation(conv_id)
    if not conv:
        raise KeyError("会话不存在")
    return conv


def _memory_persona_map() -> dict[str, dict[str, Any]]:
    return {p["id"]: p for p in store.list_personas()}


@app.get("/api/conversations/{conv_id}/memory")
def get_memory(conv_id: str, persona_id: str = "", q: str = "") -> dict[str, Any]:
    try:
        return engine.memory_snapshot(conv_id, preview_persona_id=persona_id, query=q, include_graph=True)
    except Exception as exc:
        fail(exc)
        raise


@app.post("/api/conversations/{conv_id}/memory/summarize")
def summarize_memory(conv_id: str, payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    try:
        conv = _memory_conv(conv_id)
        result = engine.memory.summarize(conv, force=bool(payload.get("force", True)), reason=str(payload.get("reason") or "manual"))
        engine.memory.update_personas(conv, _memory_persona_map())
        state_changed()
        return {**result, "memory": engine.memory_snapshot(conv_id, include_graph=True)}
    except Exception as exc:
        fail(exc)
        raise


@app.post("/api/conversations/{conv_id}/memory/rebuild")
def rebuild_memory(conv_id: str) -> dict[str, Any]:
    try:
        conv = _memory_conv(conv_id)
        result = engine.memory.rebuild(conv, _memory_persona_map())
        state_changed()
        return {**result, "memory": engine.memory_snapshot(conv_id, include_graph=True)}
    except Exception as exc:
        fail(exc)
        raise


@app.patch("/api/conversations/{conv_id}/memory/summary")
def patch_memory_summary(conv_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    try:
        conv = _memory_conv(conv_id)
        engine.memory.patch_summary(conv_id, payload, conv)
        state_changed()
        return engine.memory_snapshot(conv_id, include_graph=True)
    except Exception as exc:
        fail(exc)
        raise


@app.patch("/api/conversations/{conv_id}/memory/personas/{persona_id}")
def patch_memory_persona(conv_id: str, persona_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    try:
        _memory_conv(conv_id)
        if not store.get_persona(persona_id):
            raise KeyError("成员不存在")
        engine.memory.patch_persona(conv_id, persona_id, payload, _memory_persona_map())
        state_changed()
        return engine.memory_snapshot(conv_id, preview_persona_id=persona_id, include_graph=True)
    except Exception as exc:
        fail(exc)
        raise


@app.post("/api/conversations/{conv_id}/memory/pins")
def pin_memory_message(conv_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    try:
        conv = _memory_conv(conv_id)
        message_id = str(payload.get("message_id") or "").strip()
        if not message_id:
            raise ValueError("缺少 message_id")
        pin = engine.memory.pin_message(conv, message_id, str(payload.get("note") or ""))
        state_changed()
        return {"ok": True, "pin": pin, "memory": engine.memory_snapshot(conv_id, include_graph=True)}
    except Exception as exc:
        fail(exc)
        raise


@app.delete("/api/conversations/{conv_id}/memory/pins/{message_id}")
def unpin_memory_message(conv_id: str, message_id: str) -> dict[str, Any]:
    try:
        _memory_conv(conv_id)
        engine.memory.unpin_message(conv_id, message_id)
        state_changed()
        return {"ok": True, "memory": engine.memory_snapshot(conv_id, include_graph=True)}
    except Exception as exc:
        fail(exc)
        raise


@app.get("/api/conversations/{conv_id}/memory/preview")
def preview_memory(conv_id: str, persona_id: str = "", q: str = "") -> dict[str, Any]:
    try:
        conv = _memory_conv(conv_id)
        persona = _memory_persona_map().get(persona_id)
        if not persona:
            raise ValueError("请选择一个有效成员")
        search = getattr(engine.memory, "search", None)
        recall = search(conv_id, q, limit=8, conv=conv) if callable(search) and q.strip() else []
        return engine.memory.compose_context(conv, persona, query=q, recall=recall)
    except Exception as exc:
        fail(exc)
        raise


@app.get("/api/conversations/{conv_id}/memory/search")
def search_memory(conv_id: str, q: str = "", limit: int = 8) -> dict[str, Any]:
    try:
        conv = _memory_conv(conv_id)
        search = getattr(engine.memory, "search", None)
        if not callable(search):
            return {"query": q, "results": [], "phase": 1}
        return {"query": q, "results": search(conv_id, q, limit=limit, conv=conv), "phase": getattr(engine.memory, "phase", 1)}
    except Exception as exc:
        fail(exc)
        raise


@app.get("/api/conversations/{conv_id}/memory/timeline")
def memory_timeline(conv_id: str, limit: int = 80) -> dict[str, Any]:
    try:
        conv = _memory_conv(conv_id)
        timeline = engine.memory.timeline(conv_id, conv, limit=limit)
        graph = engine.memory.build_graph(conv, _memory_persona_map())
        return {"timeline": timeline, "graph": graph}
    except Exception as exc:
        fail(exc)
        raise


@app.get("/api/conversations/{conv_id}/memory/graph")
def memory_graph(conv_id: str) -> dict[str, Any]:
    try:
        conv = _memory_conv(conv_id)
        return engine.memory.build_graph(conv, _memory_persona_map())
    except Exception as exc:
        fail(exc)
        raise


@app.delete("/api/conversations/{conv_id}/memory")
def clear_memory(conv_id: str) -> dict[str, Any]:
    try:
        _memory_conv(conv_id)
        engine.memory.clear(conv_id)
        state_changed()
        return {"ok": True}
    except Exception as exc:
        fail(exc)
        raise



@app.post("/api/personas")
def create_persona(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    try:
        persona = store.upsert_persona({**payload, "id": None})
        state_changed()
        return persona
    except Exception as exc:
        fail(exc)
        raise


@app.patch("/api/personas/{persona_id}")
def update_persona(persona_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    try:
        if not store.get_persona(persona_id):
            raise KeyError("成员不存在")
        persona = store.upsert_persona({**payload, "id": persona_id})
        state_changed()
        return persona
    except Exception as exc:
        fail(exc)
        raise


@app.delete("/api/personas/{persona_id}")
def delete_persona(persona_id: str) -> dict[str, Any]:
    try:
        store.delete_persona(persona_id)
        state_changed()
        return {"ok": True}
    except Exception as exc:
        fail(exc)
        raise


@app.post("/api/conversations")
def create_conversation(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    try:
        conv = store.create_conversation(payload)
        state_changed()
        return conv
    except Exception as exc:
        fail(exc)
        raise


@app.patch("/api/conversations/{conv_id}")
def update_conversation(conv_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    try:
        conv = store.update_conversation(conv_id, payload)
        state_changed()
        return conv
    except Exception as exc:
        fail(exc)
        raise


@app.post("/api/conversations/{conv_id}/participants")
def add_participant(conv_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    try:
        persona_id = str(payload.get("persona_id") or "").strip()
        if not persona_id:
            raise ValueError("缺少 persona_id")
        return engine.add_participant(conv_id, persona_id)
    except Exception as exc:
        fail(exc)
        raise


@app.delete("/api/conversations/{conv_id}/participants/{persona_id}")
def remove_participant(conv_id: str, persona_id: str) -> dict[str, Any]:
    try:
        return engine.remove_participant(conv_id, persona_id)
    except Exception as exc:
        fail(exc)
        raise


@app.delete("/api/conversations/{conv_id}")
def delete_conversation(conv_id: str) -> dict[str, Any]:
    try:
        if engine.run_state(conv_id).get("running"):
            raise RuntimeError("会话正在运行，请先暂停或停止后再删除。")
        store.delete_conversation(conv_id)
        engine.memory.archive_conversation(conv_id)
        state_changed()
        return {"ok": True}
    except Exception as exc:
        fail(exc)
        raise


@app.get("/api/conversations/{conv_id}/export")
def export_conversation(conv_id: str, format: str = "md") -> Response:
    conv = store.get_conversation(conv_id, copy_value=True)
    if not conv:
        raise HTTPException(status_code=404, detail="会话不存在")
    personas = {p["id"]: p for p in store.list_personas()}
    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    stem = safe_filename(conv.get("title") or "圆桌", "roundtable")
    if (format or "md").lower() == "json":
        payload = {
            "app": "Codex Roundtable",
            "version": 1,
            "exported_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "conversation": conv,
            "personas": personas,
        }
        content = json.dumps(payload, ensure_ascii=False, indent=2)
        return export_response(content, f"{stem}-{stamp}.json", "application/json; charset=utf-8")
    content = export_markdown(conv, personas)
    return export_response(content, f"{stem}-{stamp}.md", "text/markdown; charset=utf-8")

@app.post("/api/conversations/{conv_id}/activate")
def activate_conversation(conv_id: str) -> dict[str, Any]:
    try:
        if not store.get_conversation(conv_id):
            raise KeyError("会话不存在")
        with store._lock:
            store.data["active_conversation_id"] = conv_id
            store.save()
        state_changed()
        return {"ok": True}
    except Exception as exc:
        fail(exc)
        raise


@app.delete("/api/conversations/{conv_id}/messages/{message_id}")
def delete_message(conv_id: str, message_id: str, cascade: bool = True) -> dict[str, Any]:
    try:
        return engine.delete_message(conv_id, message_id, cascade=cascade)
    except Exception as exc:
        fail(exc)
        raise


@app.post("/api/conversations/{conv_id}/messages/{message_id}/regenerate")
def regenerate_message(conv_id: str, message_id: str) -> dict[str, Any]:
    try:
        return engine.regenerate(conv_id, message_id)
    except Exception as exc:
        fail(exc)
        raise


@app.post("/api/conversations/{conv_id}/pause")
def pause_run(conv_id: str) -> dict[str, Any]:
    try:
        return engine.pause(conv_id)
    except Exception as exc:
        fail(exc)
        raise


@app.post("/api/conversations/{conv_id}/resume")
def resume_run(conv_id: str) -> dict[str, Any]:
    try:
        return engine.resume(conv_id)
    except Exception as exc:
        fail(exc)
        raise


def list_directories(raw_path: str = "") -> dict[str, Any]:
    base = Path(raw_path).expanduser() if raw_path else Path.home()
    try:
        base = base.resolve()
    except Exception:
        base = base.absolute()
    if base.is_file():
        base = base.parent
    if not base.exists():
        raise ValueError(f"目录不存在：{base}")
    if not base.is_dir():
        raise ValueError(f"不是目录：{base}")
    skip = {"$Recycle.Bin", "System Volume Information", "__pycache__", "node_modules", ".git"}
    dirs: list[dict[str, str]] = []
    try:
        entries = sorted(base.iterdir(), key=lambda item: item.name.lower())
    except PermissionError as exc:
        raise RuntimeError(f"没有权限读取：{base}") from exc
    for child in entries:
        try:
            if not child.is_dir() or child.name in skip:
                continue
            dirs.append({"name": child.name, "path": str(child)})
            if len(dirs) >= 800:
                break
        except Exception:
            continue
    drives: list[str] = []
    if os.name == "nt":
        for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
            candidate = Path(f"{letter}:\\")
            try:
                if candidate.exists():
                    drives.append(str(candidate))
            except Exception:
                continue
    return {
        "path": str(base),
        "parent": str(base.parent) if base.parent != base else "",
        "dirs": dirs,
        "drives": drives,
        "home": str(Path.home()),
        "project": str(BASE_DIR),
        "cwd": os.getcwd(),
    }


@app.get("/api/fs/list")
def fs_list(path: str = "") -> dict[str, Any]:
    try:
        return list_directories(path)
    except Exception as exc:
        fail(exc)
        raise


@app.post("/api/workspace/pick")
def workspace_pick(payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    try:
        return {"path": pick_directory(str(payload.get("initial") or ""))}
    except Exception as exc:
        fail(exc)
        raise


@app.post("/api/conversations/{conv_id}/messages")
def send_message(conv_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    try:
        message = engine.send_message(
            conv_id,
            payload.get("content", ""),
            recipient=payload.get("recipient", "all"),
            work=bool(payload.get("work", False)),
            respond=bool(payload.get("respond", True)),
        )
        return message
    except Exception as exc:
        fail(exc)
        raise


@app.post("/api/conversations/{conv_id}/start")
def start_auto(conv_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    try:
        return engine.start_auto(conv_id, rounds=int(payload.get("rounds", 1)), delay=payload.get("delay"))
    except Exception as exc:
        fail(exc)
        raise


@app.post("/api/conversations/{conv_id}/stop")
def stop_auto(conv_id: str) -> dict[str, Any]:
    try:
        return engine.stop(conv_id)
    except Exception as exc:
        fail(exc)
        raise


@app.post("/api/conversations/{conv_id}/approvals/{approval_id}")
def resolve_approval(conv_id: str, approval_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    try:
        return engine.resolve_approval(conv_id, approval_id, payload.get("decision", ""))
    except Exception as exc:
        fail(exc)
        raise


@app.post("/api/conversations/{conv_id}/turn")
def manual_turn(conv_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    try:
        persona_id = payload.get("persona_id")
        if not persona_id:
            raise ValueError("缺少 persona_id")
        if not store.get_persona(persona_id):
            raise KeyError("成员不存在")
        engine._run_async(conv_id, persona_id, "chat", None, "manual_turn")
        return {"ok": True}
    except Exception as exc:
        fail(exc)
        raise


@app.post("/api/conversations/{conv_id}/delegate")
def delegate(conv_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    try:
        persona_id = payload.get("persona_id")
        if not persona_id:
            raise ValueError("缺少 persona_id")
        return engine.delegate(conv_id, persona_id, payload.get("task", ""))
    except Exception as exc:
        fail(exc)
        raise


@app.post("/api/conversations/{conv_id}/host-review")
def host_review(conv_id: str) -> dict[str, Any]:
    try:
        return engine.host_review(conv_id)
    except Exception as exc:
        fail(exc)
        raise


@app.post("/api/conversations/{conv_id}/handoff")
def handoff(conv_id: str, payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    try:
        return engine.handoff(conv_id, payload.get("instruction", ""))
    except Exception as exc:
        fail(exc)
        raise

@app.post("/api/conversations/{conv_id}/reset")
def reset_conversation(conv_id: str, payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    try:
        if engine.run_state(conv_id).get("running"):
            raise RuntimeError("会话正在运行，请先停止。")
        store.clear_conversation(conv_id, keep_welcome=bool(payload.get("keep_welcome", True)))
        if payload.get("clear_memory", True):
            engine.memory.clear(conv_id)
        state_changed()
        return {"ok": True}
    except Exception as exc:
        fail(exc)
        raise


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket) -> None:
    await websocket.accept()
    queue = bus.register()
    try:
        await websocket.send_json({"type": "hello", "message": "connected"})
        while True:
            try:
                event = await asyncio.wait_for(queue.get(), timeout=20)
            except asyncio.TimeoutError:
                await websocket.send_json({"type": "ping"})
                continue
            await websocket.send_json(event)
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        bus.unregister(queue)


if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("ROUNDTABLE_PORT", "8899"))
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="info")
