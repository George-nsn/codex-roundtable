"""
Codex Roundtable core engine.

Each AI persona is backed by a persistent local Codex CLI thread.
Chat turns run read-only; delegated work turns run workspace-write.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import subprocess
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

from codex_app_server import run_app_server_turn
from gemini_support import GeminiLoginManager, cached_gemini_modes, gemini_status, run_gemini
from memory import MemoryManager
from model_catalog import read_codex_models

try:
    import psutil
except Exception:  # psutil is optional; pause still works via cooperative waiting.
    psutil = None


APP_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("ROUNDTABLE_DATA_DIR") or (APP_DIR / "data")).expanduser()
TMP_DIR = DATA_DIR / "tmp"
STATE_FILE = DATA_DIR / "state.json"

DATA_DIR.mkdir(parents=True, exist_ok=True)
TMP_DIR.mkdir(parents=True, exist_ok=True)


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


ROUNDTABLE_ACTION_RE = re.compile(r"\[\[ROUNDTABLE_ACTION\]\](.*?)\[\[/ROUNDTABLE_ACTION\]\]", re.S)
ALLOWED_ACTIONS = {"add_agent", "remove_agent", "set_speak_mode", "spawn_subagent"}
FILE_PERMISSION_VALUES = {"read", "workspace_write", "full_write"}


def normalize_file_permissions(value: Any) -> list[str]:
    if isinstance(value, str):
        raw_values = [value]
    elif isinstance(value, (list, tuple, set)):
        raw_values = list(value)
    else:
        raw_values = []
    permissions: list[str] = []
    for item in raw_values:
        permission = str(item or "").strip().lower()
        if permission in FILE_PERMISSION_VALUES and permission not in permissions:
            permissions.append(permission)
    return permissions


def persona_work_sandbox(persona: dict[str, Any], settings: dict[str, Any]) -> str:
    permissions = normalize_file_permissions(persona.get("file_permissions"))
    if not permissions:
        sandbox = str(settings.get("work_sandbox") or "workspace-write")
        return sandbox if sandbox in {"read-only", "workspace-write", "danger-full-access"} else "workspace-write"
    if "full_write" in permissions:
        return "danger-full-access"
    if "workspace_write" in permissions:
        return "workspace-write"
    return "read-only"


def extract_roundtable_actions(text: str) -> list[dict[str, Any]]:
    actions: list[dict[str, Any]] = []
    for match in ROUNDTABLE_ACTION_RE.finditer(text or ""):
        raw = match.group(1).strip()
        raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.I).strip()
        try:
            value = json.loads(raw)
        except Exception:
            continue
        if isinstance(value, dict) and value.get("action") in ALLOWED_ACTIONS:
            actions.append(value)
        if len(actions) >= 4:
            break
    return actions


def strip_roundtable_actions(text: str) -> str:
    cleaned = ROUNDTABLE_ACTION_RE.sub("", text or "")
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned


def normalize_workspace(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    return str(Path(text).expanduser().resolve())


def suspend_process_tree(pid: int) -> None:
    if psutil is None:
        return
    try:
        parent = psutil.Process(pid)
        procs = parent.children(recursive=True) + [parent]
        for proc in reversed(procs):
            try:
                proc.suspend()
            except Exception:
                pass
    except Exception:
        pass


def resume_process_tree(pid: int) -> None:
    if psutil is None:
        return
    try:
        parent = psutil.Process(pid)
        procs = [parent] + parent.children(recursive=True)
        for proc in procs:
            try:
                proc.resume()
            except Exception:
                pass
    except Exception:
        pass


def truncate(text: Any, limit: int) -> str:
    s = "" if text is None else str(text)
    if len(s) <= limit:
        return s
    return s[:limit] + f"\n… [已截断 {len(s) - limit} 字符]"


# USD per 1M tokens, checked 2026-11-26 against provider pricing pages and
# Artificial Analysis where a provider does not publish token pricing.
DEFAULT_MODEL_PRICES: dict[str, dict[str, float]] = {
    "mimo-v2-6-pro": {"input": 0.435, "cached_input": 0.0036, "output": 0.87},
    "claude-sonnet-4-6": {"input": 3.0, "cached_input": 0.3, "output": 15.0},
    "claude-opus-5-5": {"input": 4.0, "cached_input": 0.2, "output": 20.0},
    "ling-3-1-flash": {"input": 0.3, "cached_input": 0.06, "output": 0.9},
    "claude-opus-4-6-adaptive": {"input": 5.0, "cached_input": 0.5, "output": 25.0},
    "claude-fable-5-2": {"input": 8.0, "cached_input": 0.2, "output": 40.0},
    "grok-4-7": {"input": 2.0, "cached_input": 0.5, "output": 6.0},
    "kimi-k3-1-pro": {"input": 2.0, "cached_input": 0.2, "output": 10.0},
    "reflection-beam": {"input": 0.4, "cached_input": 0.04, "output": 1.2},
    "gpt-6-luna": {"input": 0.1, "cached_input": 0.01, "output": 0.5},
    "gpt-6-2-astra": {"input": 8.0, "cached_input": 0.4, "output": 40.0},
    "gemini-4-neon": {"input": 3.0, "cached_input": 0.15, "output": 15.0},
    "claude-haiku-5-5": {"input": 0.1, "cached_input": 0.01, "output": 0.5},
    "gemini-4-carbon": {"input": 2.0, "cached_input": 0.1, "output": 10.0},
    "gpt-6-2-sol": {"input": 2.0, "cached_input": 0.1, "output": 10.0},
    "gpt-6-1-terra": {"input": 1.0, "cached_input": 0.05, "output": 5.0},
    "claude-sonnet-5-5": {"input": 2.0, "cached_input": 0.1, "output": 10.0},
    "gpt-6-1-sol": {"input": 2.0, "cached_input": 0.1, "output": 10.0},
    "k2-horizon-375b-a23b": {"input": 0.0, "cached_input": 0.0, "output": 0.0},
    "glm-5-3": {"input": 1.4, "cached_input": 0.26, "output": 4.4},
    "gemini-4-hydrogen": {"input": 1.5, "cached_input": 0.075, "output": 7.5},
    "muse-ember": {"input": 0.1, "cached_input": 0.004, "output": 0.5},
    "claude-sonnet-4-6-adaptive": {"input": 3.0, "cached_input": 0.3, "output": 15.0},
    "nemotron-3-5-super-vl": {"input": 0.15, "cached_input": 0.05, "output": 0.5},
    "inkling-2-small": {"input": 0.3, "cached_input": 0.03, "output": 1.0},
    "mistral-large-4": {"input": 0.7, "cached_input": 0.07, "output": 2.1},
    "deepseek-v4-1-flash-1017": {"input": 0.3, "cached_input": 0.006, "output": 1.2},
    "deepseek-v4.1-flash-1017": {"input": 0.3, "cached_input": 0.006, "output": 1.2},
    "muse-wonder": {"input": 4.0, "cached_input": 0.2, "output": 20.0},
    "gpt-6-1-sol-xhigh": {"input": 2.0, "cached_input": 0.1, "output": 10.0},
    "gpt-6-astra": {"input": 10.0, "cached_input": 1.0, "output": 50.0},
    "ccs-github/gpt-6-luna": {"input": 0.1, "cached_input": 0.01, "output": 0.5},
    "ccs-github/gpt-6.2-astra": {"input": 8.0, "cached_input": 0.4, "output": 40.0},
    "ccs-github/gpt-6.2-sol": {"input": 2.0, "cached_input": 0.1, "output": 10.0},
    "ccs-github/gpt-6.1-sol": {"input": 2.0, "cached_input": 0.1, "output": 10.0},
    "ccs-github/gpt-6.1-terra": {"input": 1.0, "cached_input": 0.05, "output": 5.0},
    "ccs-github/gpt-6-astra": {"input": 10.0, "cached_input": 1.0, "output": 50.0},
    "ccs-deepseek/deepseek-flash": {"input": 0.3, "cached_input": 0.006, "output": 1.2},
}


DEFAULT_SETTINGS: dict[str, Any] = {
    "workspace": str(APP_DIR.parent),
    "codex_bin": "codex",
    "codex_home": str(Path.home() / ".codex"),
    "default_model": "",
    "turn_timeout": 300,
    "turn_delay": 1.0,
    "max_context_messages": 28,
    "work_sandbox": "workspace-write",
    "max_tool_output": 6000,
    "gemini_browser_path": "",
    "gemini_login_timeout": 600,
    "gemini_timeout": 600,
    "usage_currency": "USD",
    "model_prices": copy.deepcopy(DEFAULT_MODEL_PRICES),
}


DEFAULT_PERSONAS: list[dict[str, Any]] = [
    {
        "id": "p-architect",
        "name": "架构师",
        "emoji": "🏛️",
        "color": "#7c9cff",
        "role": "负责系统设计、需求拆解、技术选型和风险判断。偏好可落地、可验证的方案，会主动指出架构上的取舍。",
        "model": "",
        "max_chars": 520,
        "can_delegate": True,
        "created_at": now_iso(),
    },
    {
        "id": "p-builder",
        "name": "实现者",
        "emoji": "🛠️",
        "color": "#5ee0a0",
        "role": "负责具体实现、代码审查和调试。关注可运行性、边界条件、错误处理和最小可行改动。",
        "model": "",
        "max_chars": 520,
        "can_delegate": True,
        "created_at": now_iso(),
    },
    {
        "id": "p-critic",
        "name": "批判者",
        "emoji": "🔍",
        "color": "#ffb86b",
        "role": "负责挑刺、找漏洞、提出反例和失败场景，防止群体盲思。语气直接，但必须给出建设性替代方案。",
        "model": "",
        "max_chars": 480,
        "can_delegate": True,
        "created_at": now_iso(),
    },
    {
        "id": "p-pm",
        "name": "产品经理",
        "emoji": "🎯",
        "color": "#f38ba8",
        "role": "负责用户价值、范围控制、优先级和验收标准。会把讨论拉回到真实使用场景和可交付结果。",
        "model": "",
        "max_chars": 480,
        "can_delegate": True,
        "created_at": now_iso(),
    },
]


def normalize_persona_fields(persona: dict[str, Any]) -> None:
    persona.setdefault("provider", "codex")
    persona.setdefault("reasoning_effort", "")
    persona.setdefault("fallback_provider", "")
    persona.setdefault("fallback_model", "")
    persona.setdefault("fallback_reasoning_effort", "")
    persona.setdefault("fallback_gemini_thinking", "")
    persona.setdefault("gemini_model", "")
    persona.setdefault("gemini_fallback_model", "")
    if not persona.get("fallback_provider"):
        if persona.get("fallback_model"):
            persona["fallback_provider"] = "codex"
        elif persona.get("gemini_fallback_model"):
            persona["fallback_provider"] = "gemini_web"
            persona["fallback_model"] = persona.get("gemini_fallback_model") or ""
    persona.setdefault("gemini_gem", "")
    persona.setdefault("gemini_thinking", "")
    persona.setdefault("speak_mode", "free")
    persona.setdefault("is_host", False)
    persona.setdefault("can_spawn_subagents", False)
    persona.setdefault("file_permissions", [])
    persona.setdefault("require_approval", False)
    persona["file_permissions"] = normalize_file_permissions(persona.get("file_permissions"))
    persona["require_approval"] = bool(persona.get("require_approval"))
    persona["is_host"] = bool(persona.get("is_host"))
    persona["can_spawn_subagents"] = bool(persona.get("can_spawn_subagents"))
    mode = str(persona.get("speak_mode") or "").strip().lower()
    if mode not in {"free", "mention_only", "self_select", "observer"}:
        persona["speak_mode"] = "free"
    thinking = str(persona.get("gemini_thinking") or "").strip().lower()
    if thinking in {"standard", "normal", "off", "false"}:
        persona["gemini_thinking"] = "medium"
    elif thinking in {"extended", "extended_thinking", "deep", "true"}:
        persona["gemini_thinking"] = "high"
    elif thinking not in {"", "low", "medium", "high", "default"}:
        persona["gemini_thinking"] = ""
    if str(persona.get("gemini_thinking") or "").lower() == "default":
        persona["gemini_thinking"] = ""
    model = str(persona.get("gemini_model") or "").strip()
    if model.upper().startswith(("ADVANCED_", "PLUS_", "BASIC_")):
        persona["gemini_model"] = ""


def default_state() -> dict[str, Any]:
    conv_id = "c-main"
    return {
        "version": 1,
        "settings": copy.deepcopy(DEFAULT_SETTINGS),
        "personas": copy.deepcopy(DEFAULT_PERSONAS),
        "conversations": [
            {
                "id": conv_id,
                "title": "第一个圆桌",
                "topic": "如何把一个模糊想法拆成可执行、可验证的工程方案？",
                "participant_ids": ["p-architect", "p-builder", "p-critic"],
                "workspace": "",
                "auto_host": True,
                "max_agents": 8,
                "subagents": [],
                "host_log": [],
                "messages": [
                    {
                        "id": new_id("m"),
                        "role": "system",
                        "persona_id": None,
                        "name": "系统",
                        "content": "这是一个本地多 AI 圆桌。输入主题后点击「开始自由对话」，成员会轮流发言；也可以选择某位成员「派活」，让它的 Codex 线程直接在工作区执行任务。",
                        "created_at": now_iso(),
                        "meta": {"kind": "welcome"},
                    }
                ],
                "sessions": {},
                "created_at": now_iso(),
                "updated_at": now_iso(),
            }
        ],
        "active_conversation_id": conv_id,
    }


class StateStore:
    def __init__(self, path: Path = STATE_FILE):
        self.path = path
        self._lock = threading.RLock()
        self.data = self._load()
        self._recover_interrupted()

    def _load(self) -> dict[str, Any]:
        if not self.path.exists():
            data = default_state()
            for persona in data["personas"]:
                normalize_persona_fields(persona)
            self._write(data)
            return data
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            backup = self.path.with_suffix(f".broken-{int(time.time())}.json")
            try:
                self.path.replace(backup)
            except Exception:
                pass
            data = default_state()
            self._write(data)
            return data

        base = default_state()
        for key, value in base.items():
            data.setdefault(key, value)
        for key, value in DEFAULT_SETTINGS.items():
            data.setdefault("settings", {}).setdefault(key, value)
        if not data.get("personas"):
            data["personas"] = copy.deepcopy(DEFAULT_PERSONAS)
        for persona in data["personas"]:
            normalize_persona_fields(persona)
        if not data.get("conversations"):
            data["conversations"] = base["conversations"]
        for conv in data["conversations"]:
            conv.setdefault("workspace", "")
            conv.setdefault("auto_host", True)
            conv.setdefault("max_agents", 8)
            conv.setdefault("file_changes", [])
            conv.setdefault("subagents", [])
            conv.setdefault("host_log", [])
        if not data.get("active_conversation_id"):
            data["active_conversation_id"] = data["conversations"][0]["id"]
        return data

    def _write(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)

    def save(self) -> None:
        with self._lock:
            self._write(self.data)

    def _recover_interrupted(self) -> None:
        changed = False
        for conv in self.data.get("conversations", []):
            for msg in conv.get("messages", []):
                meta = msg.get("meta") or {}
                if meta.get("status") == "running":
                    meta["status"] = "error"
                    meta["error"] = "服务重启，任务已中断。"
                    msg["meta"] = meta
                    changed = True
        if changed:
            self.save()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self.data)

    def settings(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self.data["settings"])

    def update_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            allowed = set(DEFAULT_SETTINGS)
            for key, value in patch.items():
                if key in allowed:
                    self.data["settings"][key] = value
            self.save()
            return copy.deepcopy(self.data["settings"])

    def list_personas(self) -> list[dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self.data["personas"])

    def get_persona(self, persona_id: str) -> Optional[dict[str, Any]]:
        with self._lock:
            for persona in self.data["personas"]:
                if persona["id"] == persona_id:
                    return copy.deepcopy(persona)
            return None

    def upsert_persona(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            persona_id = payload.get("id") or new_id("p")
            existing = next((p for p in self.data["personas"] if p["id"] == persona_id), None)
            defaults = {
                "id": persona_id,
                "name": "新成员",
                "emoji": "🤖",
                "color": "#7c9cff",
                "role": "负责从自己的专业角度参与讨论。",
                "model": "",
                "fallback_provider": "",
                "fallback_model": "",
                "fallback_reasoning_effort": "",
                "fallback_gemini_thinking": "",
                "max_chars": 500,
                "can_delegate": True,
                "provider": "codex",
                "reasoning_effort": "",
                "gemini_model": "",
                "gemini_fallback_model": "",
                "gemini_gem": "",
                "gemini_thinking": "",
                "speak_mode": "free",
                "is_host": False,
                "can_spawn_subagents": False,
                "created_at": now_iso(),
            }
            if existing:
                persona = {**existing, **payload, "id": persona_id}
            else:
                persona = {**defaults, **payload, "id": persona_id}
            normalize_persona_fields(persona)
            if existing:
                existing.update(persona)
            else:
                self.data["personas"].append(persona)
            self.save()
            return copy.deepcopy(persona)

    def delete_persona(self, persona_id: str) -> None:
        with self._lock:
            self.data["personas"] = [p for p in self.data["personas"] if p["id"] != persona_id]
            for conv in self.data["conversations"]:
                conv["participant_ids"] = [pid for pid in conv.get("participant_ids", []) if pid != persona_id]
                conv["sessions"] = {
                    k: v for k, v in (conv.get("sessions") or {}).items() if not k.startswith(persona_id + ":")
                }
            self.save()

    def list_conversations(self) -> list[dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self.data["conversations"])

    def get_conversation(self, conv_id: str, copy_value: bool = False) -> Optional[dict[str, Any]]:
        with self._lock:
            for conv in self.data["conversations"]:
                if conv["id"] == conv_id:
                    return copy.deepcopy(conv) if copy_value else conv
            return None

    def create_conversation(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            conv_id = payload.get("id") or new_id("c")
            participants = payload.get("participant_ids") or [p["id"] for p in self.data["personas"][:3]]
            workspace = normalize_workspace(payload.get("workspace"))
            if workspace and not Path(workspace).is_dir():
                raise ValueError(f"工作区不存在或不是目录：{workspace}")
            conv = {
                "id": conv_id,
                "title": payload.get("title") or "新圆桌",
                "topic": payload.get("topic") or "我们今天讨论什么？",
                "participant_ids": participants,
                "workspace": workspace,
                "auto_host": bool(payload.get("auto_host", True)),
                "max_agents": int(payload.get("max_agents") or 8),
                "subagents": [],
                "host_log": [],
                "messages": [
                    {
                        "id": new_id("m"),
                        "role": "system",
                        "persona_id": None,
                        "name": "系统",
                        "content": "圆桌已创建。输入主题，或直接开始自由对话。",
                        "created_at": now_iso(),
                        "meta": {"kind": "welcome"},
                    }
                ],
                "sessions": {},
                "created_at": now_iso(),
                "updated_at": now_iso(),
            }
            self.data["conversations"].insert(0, conv)
            self.data["active_conversation_id"] = conv_id
            self.save()
            return copy.deepcopy(conv)

    def update_conversation(self, conv_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            conv = next((c for c in self.data["conversations"] if c["id"] == conv_id), None)
            if not conv:
                raise KeyError("conversation not found")
            for key in ("title", "topic", "participant_ids"):
                if key in patch:
                    conv[key] = patch[key]
            if "auto_host" in patch:
                conv["auto_host"] = bool(patch.get("auto_host"))
            if "file_changes" in patch:
                conv["file_changes"] = patch.get("file_changes") or []
            if "workspace" in patch:
                workspace = normalize_workspace(patch.get("workspace"))
                if workspace:
                    path = Path(workspace)
                    if not path.exists() or not path.is_dir():
                        raise ValueError(f"工作区不存在或不是目录：{workspace}")
                conv["workspace"] = workspace
            conv["updated_at"] = now_iso()
            self.save()
            return copy.deepcopy(conv)

    def delete_conversation(self, conv_id: str) -> None:
        with self._lock:
            self.data["conversations"] = [c for c in self.data["conversations"] if c["id"] != conv_id]
            if self.data.get("active_conversation_id") == conv_id:
                self.data["active_conversation_id"] = self.data["conversations"][0]["id"] if self.data["conversations"] else None
            self.save()

    def add_message(self, conv_id: str, **fields: Any) -> dict[str, Any]:
        with self._lock:
            conv = next((c for c in self.data["conversations"] if c["id"] == conv_id), None)
            if not conv:
                raise KeyError("conversation not found")
            message = {
                "id": fields.get("id") or new_id("m"),
                "role": fields.get("role", "assistant"),
                "persona_id": fields.get("persona_id"),
                "name": fields.get("name") or "AI",
                "content": fields.get("content") or "",
                "created_at": fields.get("created_at") or now_iso(),
                "meta": fields.get("meta") or {},
            }
            conv["messages"].append(message)
            conv["updated_at"] = now_iso()
            self.save()
            return copy.deepcopy(message)

    def patch_message(self, conv_id: str, message_id: str, **patch: Any) -> Optional[dict[str, Any]]:
        with self._lock:
            conv = next((c for c in self.data["conversations"] if c["id"] == conv_id), None)
            if not conv:
                return None
            for msg in conv["messages"]:
                if msg["id"] == message_id:
                    if "content" in patch:
                        msg["content"] = patch["content"]
                    if "meta" in patch:
                        msg["meta"] = patch["meta"]
                    if "name" in patch:
                        msg["name"] = patch["name"]
                    conv["updated_at"] = now_iso()
                    return copy.deepcopy(msg)
            return None

    def delete_messages(self, conv_id: str, message_ids: list[str]) -> list[dict[str, Any]]:
        with self._lock:
            conv = next((c for c in self.data["conversations"] if c["id"] == conv_id), None)
            if not conv:
                raise KeyError("conversation not found")
            wanted = set(message_ids)
            deleted = [copy.deepcopy(m) for m in conv["messages"] if m.get("id") in wanted]
            if deleted:
                conv["messages"] = [m for m in conv["messages"] if m.get("id") not in wanted]
                conv["updated_at"] = now_iso()
                self.save()
            return deleted

    def clear_conversation(self, conv_id: str, keep_welcome: bool = True) -> None:
        with self._lock:
            conv = next((c for c in self.data["conversations"] if c["id"] == conv_id), None)
            if not conv:
                raise KeyError("conversation not found")
            conv["sessions"] = {}
            conv["file_changes"] = []
            if keep_welcome:
                conv["messages"] = [m for m in conv["messages"] if (m.get("meta") or {}).get("kind") == "welcome"]
                if not conv["messages"]:
                    conv["messages"] = [
                        {
                            "id": new_id("m"),
                            "role": "system",
                            "persona_id": None,
                            "name": "系统",
                            "content": "对话已清空。",
                            "created_at": now_iso(),
                            "meta": {"kind": "welcome"},
                        }
                    ]
            else:
                conv["messages"] = []
            conv["updated_at"] = now_iso()
            self.save()

    def get_session(self, conv_id: str, persona_id: str, mode: str) -> Optional[dict[str, Any]]:
        with self._lock:
            conv = next((c for c in self.data["conversations"] if c["id"] == conv_id), None)
            if not conv:
                return None
            session = (conv.get("sessions") or {}).get(f"{persona_id}:{mode}")
            return copy.deepcopy(session) if session else None

    def set_session(self, conv_id: str, persona_id: str, mode: str, session: dict[str, Any]) -> None:
        with self._lock:
            conv = next((c for c in self.data["conversations"] if c["id"] == conv_id), None)
            if not conv:
                return
            conv.setdefault("sessions", {})[f"{persona_id}:{mode}"] = session
            self.save()

    def clear_session(self, conv_id: str, persona_id: str, mode: str) -> None:
        with self._lock:
            conv = next((c for c in self.data["conversations"] if c["id"] == conv_id), None)
            if not conv:
                return
            (conv.get("sessions") or {}).pop(f"{persona_id}:{mode}", None)
            self.save()


class EventBus:
    def __init__(self) -> None:
        self.loop = None
        self._queues: set[Any] = set()
        self._lock = threading.Lock()

    def bind(self, loop: Any) -> None:
        self.loop = loop

    def register(self) -> Any:
        import asyncio
        queue = asyncio.Queue()
        with self._lock:
            self._queues.add(queue)
        return queue

    def unregister(self, queue: Any) -> None:
        with self._lock:
            self._queues.discard(queue)

    def publish(self, event: dict[str, Any]) -> None:
        if self.loop is None:
            return
        with self._lock:
            queues = list(self._queues)
        for queue in queues:
            try:
                self.loop.call_soon_threadsafe(queue.put_nowait, event)
            except RuntimeError:
                pass


class RunResult:
    def __init__(self) -> None:
        self.text = ""
        self.thread_id: Optional[str] = None
        self.usage: dict[str, Any] = {}
        self.events: list[dict[str, Any]] = []
        self.error: Optional[str] = None
        self.stderr = ""
        self.duration = 0.0
        self.exit_code: Optional[int] = None
        self.stopped = False
        self.timed_out = False


class CodexRunner:
    def __init__(self, store: StateStore):
        self.store = store

    def _settings(self) -> dict[str, Any]:
        settings = self.store.settings()
        settings["workspace"] = str(Path(settings.get("workspace") or APP_DIR.parent).expanduser())
        settings["codex_home"] = str(Path(settings.get("codex_home") or (Path.home() / ".codex")).expanduser())
        return settings

    def run(
        self,
        prompt: str,
        persona: dict[str, Any],
        mode: str,
        resume_thread_id: Optional[str],
        stop_event: threading.Event,
        on_event: Callable[[dict[str, Any]], None],
        workspace: Optional[str] = None,
        pause_event: Optional[threading.Event] = None,
        approval_callback: Optional[Callable[[dict[str, Any]], Optional[str]]] = None,
    ) -> RunResult:
        result = RunResult()
        started = time.monotonic()
        pause_event = pause_event or threading.Event()
        settings = self._settings()
        codex_bin = settings.get("codex_bin") or "codex"
        workspace = Path(workspace or settings["workspace"]).expanduser()
        if not workspace.exists():
            result.error = f"工作区不存在：{workspace}"
            return result

        sandbox = "read-only" if mode == "chat" else persona_work_sandbox(persona, settings)
        if sandbox not in ("read-only", "workspace-write", "danger-full-access"):
            sandbox = "workspace-write"
        if mode == "work" and persona.get("require_approval") and approval_callback is not None:
            return run_app_server_turn(
                prompt,
                persona,
                mode,
                resume_thread_id,
                workspace,
                sandbox,
                settings,
                on_event,
                stop_event,
                pause_event=pause_event,
                approval_callback=approval_callback,
            )
        model = (persona.get("model") or settings.get("default_model") or "").strip()
        last_file = TMP_DIR / f"last-{uuid.uuid4().hex}.txt"
        cmd: list[str] = [codex_bin, "exec"]

        reasoning_effort = str(persona.get("reasoning_effort") or "").strip()
        if resume_thread_id:
            cmd += ["resume", "--json", "--skip-git-repo-check"]
            if model:
                cmd += ["-m", model]
            if reasoning_effort:
                cmd += ["-c", f'model_reasoning_effort="{reasoning_effort}"']
            cmd += ["-o", str(last_file), str(resume_thread_id), "-"]
        else:
            cmd += ["--json", "--skip-git-repo-check", "--sandbox", sandbox, "-C", str(workspace)]
            if model:
                cmd += ["-m", model]
            if reasoning_effort:
                cmd += ["-c", f'model_reasoning_effort="{reasoning_effort}"']
            cmd += ["-o", str(last_file), "-"]

        env = os.environ.copy()
        env["CODEX_HOME"] = settings["codex_home"]
        env.setdefault("HOME", str(Path.home()))
        if os.name == "nt":
            env.setdefault("USERPROFILE", str(Path.home()))
        env["PYTHONIOENCODING"] = "utf-8"
        env["NO_COLOR"] = "1"

        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        proc: Optional[subprocess.Popen[str]] = None
        stderr_lines: list[str] = []
        timeout = float(settings.get("turn_timeout") or 300)
        max_tool_output = int(settings.get("max_tool_output") or 6000)

        try:
            proc = subprocess.Popen(
                cmd,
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
            result.error = f"启动 Codex 失败：{exc}"
            return result

        def feed_stdin() -> None:
            try:
                if proc and proc.stdin:
                    proc.stdin.write(prompt)
                    proc.stdin.close()
            except Exception:
                pass

        def read_stderr() -> None:
            try:
                if proc and proc.stderr:
                    for line in proc.stderr:
                        line = line.rstrip()
                        if line:
                            stderr_lines.append(line)
                            if len(stderr_lines) > 200:
                                del stderr_lines[:50]
            except Exception:
                pass

        def kill_proc() -> None:
            if not proc or proc.poll() is not None:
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

        suspend_state = {"suspended": False, "paused_at": 0.0, "deadline": started + timeout}

        def watch() -> None:
            while proc and proc.poll() is None:
                if pause_event.is_set():
                    if not suspend_state["suspended"]:
                        suspend_process_tree(proc.pid)
                        suspend_state["suspended"] = True
                        suspend_state["paused_at"] = time.monotonic()
                    time.sleep(0.2)
                    continue
                if suspend_state["suspended"]:
                    resume_process_tree(proc.pid)
                    suspend_state["suspended"] = False
                    if suspend_state["paused_at"]:
                        suspend_state["deadline"] += time.monotonic() - suspend_state["paused_at"]
                        suspend_state["paused_at"] = 0.0
                if stop_event.is_set():
                    result.stopped = True
                    kill_proc()
                    return
                if time.monotonic() > suspend_state["deadline"]:
                    result.timed_out = True
                    kill_proc()
                    return
                time.sleep(0.25)

        stdin_thread = threading.Thread(target=feed_stdin, daemon=True)
        stderr_thread = threading.Thread(target=read_stderr, daemon=True)
        watch_thread = threading.Thread(target=watch, daemon=True)
        stdin_thread.start()
        stderr_thread.start()
        watch_thread.start()

        final_text = ""
        try:
            if proc.stdout:
                for raw_line in proc.stdout:
                    line = raw_line.strip()
                    if not line:
                        continue
                    if not line.startswith("{"):
                        continue
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(event, dict):
                        continue
                    etype = event.get("type")
                    if etype == "thread.started":
                        result.thread_id = event.get("thread_id") or result.thread_id
                        on_event({"type": "thread", "thread_id": result.thread_id})
                    elif etype == "turn.started":
                        on_event({"type": "turn_started"})
                    elif etype in ("item.started", "item.completed"):
                        item = event.get("item") or {}
                        itype = item.get("type")
                        completed = etype == "item.completed"
                        if itype == "agent_message" and completed:
                            final_text = item.get("text") or final_text
                            on_event({"type": "assistant_text", "text": final_text})
                        elif itype == "command_execution":
                            tool = {
                                "kind": "command",
                                "id": item.get("id"),
                                "status": item.get("status"),
                                "command": truncate(item.get("command"), 2500),
                                "output": truncate(item.get("aggregated_output"), max_tool_output),
                                "exit_code": item.get("exit_code"),
                            }
                            result.events.append({"type": "tool", "tool": tool})
                            on_event({"type": "tool", "tool": tool})
                        elif itype in ("file_change", "patch_apply"):
                            tool = {
                                "kind": "file",
                                "id": item.get("id"),
                                "status": item.get("status"),
                                "changes": item.get("changes") or [],
                                "summary": truncate(item.get("changes") or item.get("summary") or "文件变更", max_tool_output),
                            }
                            result.events.append({"type": "tool", "tool": tool})
                            on_event({"type": "tool", "tool": tool})
                        elif itype == "mcp_tool_call":
                            tool = {
                                "kind": "mcp",
                                "id": item.get("id"),
                                "status": item.get("status"),
                                "summary": truncate(item.get("tool") or item.get("name") or "MCP 工具", 500),
                                "output": truncate(item.get("result") or item.get("arguments"), max_tool_output),
                            }
                            result.events.append({"type": "tool", "tool": tool})
                            on_event({"type": "tool", "tool": tool})
                        elif itype == "web_search":
                            tool = {
                                "kind": "search",
                                "id": item.get("id"),
                                "status": item.get("status"),
                                "summary": truncate(item.get("query") or "网页搜索", 800),
                                "output": truncate(item.get("results"), max_tool_output),
                            }
                            result.events.append({"type": "tool", "tool": tool})
                            on_event({"type": "tool", "tool": tool})
                        elif itype == "reasoning":
                            text = item.get("text") or item.get("summary")
                            if completed and text:
                                on_event({"type": "thinking", "text": truncate(text, 2000)})
                        elif completed and itype:
                            on_event({"type": "item", "item": item})
                    elif etype == "turn.completed":
                        result.usage = event.get("usage") or {}
                        on_event({"type": "usage", "usage": result.usage})
                    elif etype == "error":
                        msg = event.get("message") or event.get("error") or json.dumps(event, ensure_ascii=False)
                        result.error = truncate(msg, 2000)
                        on_event({"type": "error", "message": result.error})

                    if result.stopped or result.timed_out:
                        break

            try:
                result.exit_code = proc.wait(timeout=12)
            except subprocess.TimeoutExpired:
                result.timed_out = True
                kill_proc()
                try:
                    result.exit_code = proc.wait(timeout=5)
                except Exception:
                    result.exit_code = None
        finally:
            if suspend_state["suspended"] and proc:
                resume_process_tree(proc.pid)
                suspend_state["suspended"] = False
            for thread in (stdin_thread, stderr_thread, watch_thread):
                try:
                    thread.join(timeout=2)
                except Exception:
                    pass
            if proc and proc.poll() is None:
                kill_proc()

        result.duration = round(time.monotonic() - started, 2)
        result.stderr = "\n".join(stderr_lines[-40:])
        if last_file.exists():
            try:
                file_text = last_file.read_text(encoding="utf-8", errors="replace").strip()
                if file_text:
                    final_text = file_text
            except Exception:
                pass
            try:
                last_file.unlink()
            except Exception:
                pass

        result.text = (final_text or "").strip()
        if result.stopped:
            result.error = "已停止。"
        elif result.timed_out:
            result.error = f"执行超时（>{int(timeout)} 秒）。"
        elif not result.text:
            tail = result.stderr.strip().splitlines()[-8:]
            detail = "\n".join(tail)
            result.error = "Codex 没有返回文本。" + (f"\n{detail}" if detail else "")
        return result


class RoundtableEngine:
    def __init__(self, store: StateStore, bus: EventBus):
        self.store = store
        self.bus = bus
        self.runner = CodexRunner(store)
        self.memory = MemoryManager(DATA_DIR / "memory")
        self.gemini_login = GeminiLoginManager(store)
        self._lock = threading.RLock()
        self._active_turns: dict[str, bool] = {}
        self._auto_running: dict[str, bool] = {}
        self._stop_events: dict[str, threading.Event] = {}
        self._pause_events: dict[str, threading.Event] = {}
        self._current: dict[str, dict[str, Any]] = {}
        self._approvals: dict[str, dict[str, Any]] = {}
        self._codex_sem = threading.Semaphore(2)

    def pending_approvals(self, conv_id: Optional[str] = None) -> list[dict[str, Any]]:
        with self._lock:
            rows = []
            for approval_id, item in self._approvals.items():
                if conv_id and item.get("conversation_id") != conv_id:
                    continue
                rows.append(
                    {
                        key: value
                        for key, value in item.items()
                        if key not in {"event", "decision"}
                    }
                    | {"id": approval_id}
                )
            return sorted(rows, key=lambda item: item.get("created_at") or "")

    def resolve_approval(self, conv_id: str, approval_id: str, decision: str) -> dict[str, Any]:
        decision = str(decision or "").strip()
        if decision not in {"accept", "acceptForSession", "decline", "cancel"}:
            raise ValueError("无效的审批决定。")
        with self._lock:
            item = self._approvals.get(approval_id)
            if not item or item.get("conversation_id") != conv_id:
                raise KeyError("审批请求不存在或已结束。")
            allowed = {
                value
                for value in (item.get("available_decisions") or [])
                if isinstance(value, str)
            }
            if decision == "acceptForSession" and "acceptForSession" not in allowed and "accept" in allowed:
                decision = "accept"
            if decision == "decline" and "decline" not in allowed and "cancel" in allowed:
                decision = "cancel"
            if allowed and decision not in allowed:
                raise ValueError("该审批不支持这个决定。")
            item["decision"] = decision
            item["event"].set()
            summary = {
                key: value
                for key, value in item.items()
                if key not in {"event", "decision"}
            }
        self.bus.publish(
            {
                "type": "turn.event",
                "conversation_id": conv_id,
                "message_id": summary.get("message_id"),
                "event": {"type": "approval_resolved", "approval_id": approval_id, "decision": decision},
            }
        )
        return {"ok": True, "id": approval_id, "decision": decision}

    def _wait_for_approval(
        self,
        conv_id: str,
        message_id: str,
        payload: dict[str, Any],
        stop_event: threading.Event,
    ) -> str:
        approval_id = new_id("ap")
        record = {
            **payload,
            "id": approval_id,
            "conversation_id": conv_id,
            "message_id": message_id,
            "created_at": now_iso(),
            "event": threading.Event(),
            "decision": "decline",
        }
        with self._lock:
            self._approvals[approval_id] = record
        public = {k: v for k, v in record.items() if k not in {"event", "decision"}}
        self.bus.publish(
            {
                "type": "turn.event",
                "conversation_id": conv_id,
                "message_id": message_id,
                "event": {"type": "approval_request", "request": public},
            }
        )
        timeout = float(self.store.settings().get("turn_timeout") or 300)
        deadline = time.monotonic() + timeout
        try:
            while time.monotonic() < deadline:
                if record["event"].wait(timeout=0.25):
                    return str(record.get("decision") or "decline")
                if stop_event.is_set():
                    return "cancel"
            return "cancel"
        finally:
            with self._lock:
                self._approvals.pop(approval_id, None)

    def run_state(self, conv_id: Optional[str] = None) -> dict[str, Any]:
        with self._lock:
            if conv_id:
                return {
                    "running": bool(self._auto_running.get(conv_id) or self._active_turns.get(conv_id)),
                    "auto": bool(self._auto_running.get(conv_id)),
                    **(self._current.get(conv_id) or {}),
                }
            return {
                cid: {
                    "running": bool(self._auto_running.get(cid) or self._active_turns.get(cid)),
                    "auto": bool(self._auto_running.get(cid)),
                    **(self._current.get(cid) or {}),
                }
                for cid in set(self._auto_running) | set(self._active_turns)
            }

    def _publish_run(self, conv_id: str) -> None:
        state = self.run_state(conv_id)
        self.bus.publish({"type": "run.state", "conversation_id": conv_id, **state})

    def _require(self, conv_id: str) -> dict[str, Any]:
        conv = self.store.get_conversation(conv_id)
        if not conv:
            raise KeyError("会话不存在")
        return conv

    def _persona(self, persona_id: str) -> dict[str, Any]:
        persona = self.store.get_persona(persona_id)
        if not persona:
            raise KeyError("成员不存在")
        return persona

    def _workspace(self, conv: dict[str, Any]) -> str:
        settings = self.store.settings()
        return normalize_workspace(conv.get("workspace") or settings.get("workspace"))

    def _gemini_proxy(self, persona: dict[str, Any]) -> dict[str, Any]:
        return {
            **persona,
            "id": f"{persona['id']}__codex",
            "name": f"{persona.get('name', 'Gemini')} · Codex",
            "emoji": "⚡",
            "role": f"你是 {persona.get('name', 'Gemini')} 的本地执行代理。{persona.get('role', '')} 你负责实际修改工作区、运行命令并汇报结果。",
            "provider": "codex",
            "model": "",
            "reasoning_effort": "",
            "gemini_model": "",
            "gemini_gem": "",
            "speak_mode": "free",
            "is_host": False,
            "can_spawn_subagents": False,
            "max_chars": 800,
            "can_delegate": True,
        }

    def _participants(self, conv: dict[str, Any]) -> list[dict[str, Any]]:
        personas = {p["id"]: p for p in self.store.list_personas()}
        return [personas[pid] for pid in conv.get("participant_ids", []) if pid in personas]

    def _record_file_changes(self, conv_id: str, tool: dict[str, Any], message_id: str, persona_name: str = "") -> None:
        raw = tool.get("changes") or []
        if isinstance(raw, dict):
            raw = [raw]
        entries: list[dict[str, Any]] = []
        if isinstance(raw, list):
            for item in raw:
                if isinstance(item, dict):
                    path = str(item.get("path") or item.get("file") or item.get("filename") or "").strip()
                    kind = str(item.get("kind") or item.get("change_type") or item.get("type") or "update").lower()
                    if not path:
                        continue
                else:
                    path = str(item or "").strip()
                    kind = "update"
                    if not path:
                        continue
                if any(token in kind for token in ("add", "create", "new")):
                    kind = "add"
                elif any(token in kind for token in ("del", "remove")):
                    kind = "delete"
                else:
                    kind = "update"
                entries.append({
                    "id": hashlib.sha1((message_id + "|" + path + "|" + kind).encode("utf-8")).hexdigest()[:12],
                    "path": path,
                    "kind": kind,
                    "message_id": message_id,
                    "persona_name": persona_name,
                    "summary": truncate(str(tool.get("summary") or ""), 400),
                    "created_at": now_iso(),
                })
        if not entries and tool.get("summary"):
            summary = str(tool.get("summary") or "").strip()
            if summary and summary != "文件变更":
                entries.append({
                    "id": hashlib.sha1((message_id + "|" + summary).encode("utf-8")).hexdigest()[:12],
                    "path": truncate(summary, 180),
                    "kind": "update",
                    "message_id": message_id,
                    "persona_name": persona_name,
                    "summary": truncate(summary, 400),
                    "created_at": now_iso(),
                })
        if not entries:
            return
        conv = self._require(conv_id)
        existing = [item for item in (conv.get("file_changes") or []) if isinstance(item, dict)]
        new_keys = {(item.get("path"), item.get("kind"), item.get("message_id")) for item in entries}
        existing = [item for item in existing if (item.get("path"), item.get("kind"), item.get("message_id")) not in new_keys]
        existing.extend(entries)
        existing = existing[-160:]
        self.store.update_conversation(conv_id, {"file_changes": existing})
        self.bus.publish({"type": "filechanges.updated", "conversation_id": conv_id, "file_changes": existing})

    def _purge_file_changes(self, conv_id: str, message_ids: list[str]) -> None:
        conv = self._require(conv_id)
        wanted = {str(x) for x in message_ids}
        existing = [item for item in (conv.get("file_changes") or []) if str(item.get("message_id")) not in wanted]
        if len(existing) != len(conv.get("file_changes") or []):
            self.store.update_conversation(conv_id, {"file_changes": existing})
            self.bus.publish({"type": "filechanges.updated", "conversation_id": conv_id, "file_changes": existing})

    def _persona_map(self) -> dict[str, dict[str, Any]]:
        return {p["id"]: p for p in self.store.list_personas()}

    def _fallback_target(self, persona: dict[str, Any], primary_provider: str, primary_id: str) -> Optional[tuple[str, str]]:
        provider = str(persona.get("fallback_provider") or "").strip().lower()
        target = str(persona.get("fallback_model") or "").strip()
        legacy_gemini = str(persona.get("gemini_fallback_model") or "").strip()
        if not target and legacy_gemini:
            provider = "gemini_web"
            target = legacy_gemini
        if not target:
            return None
        if provider not in {"codex", "gemini_web"}:
            provider = "codex"
        if provider == primary_provider and target == primary_id:
            return None
        return provider, target

    def _fallback_reasoning_effort(self, model_id: str, current: str) -> str:
        try:
            catalog = read_codex_models(self.store.settings())
            model = next((item for item in catalog.get("models", []) if item.get("id") == model_id), None)
            if not model:
                return current
            levels = {str(level.get("effort") or "") for level in (model.get("reasoning_levels") or [])}
            if current and current in levels:
                return current
            return str(model.get("default_reasoning_effort") or "")
        except Exception:
            return current

    @staticmethod
    def _fallback_allowed(result: Any, stop_event: Optional[threading.Event], tool_events: list[dict[str, Any]]) -> bool:
        if not getattr(result, "error", None):
            return False
        if stop_event and stop_event.is_set():
            return False
        if "已停止" in str(getattr(result, "error", "")):
            return False
        if tool_events:
            return False
        return True

    def memory_context(self, conv: dict[str, Any], persona: dict[str, Any], query: str = "") -> str:
        """Build the stable, inspectable memory block injected into a prompt."""
        try:
            recall = []
            search = getattr(self.memory, "search", None)
            if callable(search) and (query or "").strip():
                recall = search(str(conv.get("id") or ""), query, limit=6)
            context = self.memory.compose_context(conv, persona, query=query, recall=recall)
            return str(context.get("combined") or "")
        except Exception as exc:
            # Memory must never make an otherwise valid turn fail.
            self.bus.publish({"type": "toast", "level": "error", "message": f"记忆注入失败：{truncate(exc, 160)}"})
            return ""

    def _memory_after_turn(self, conv_id: str, reason: str = "turn", force: bool = False) -> None:
        try:
            conv = self._require(conv_id)
            persona_map = self._persona_map()
            settings = self.store.settings()
            threshold = int(settings.get("memory_summary_threshold") or 8)
            if force:
                result = self.memory.summarize(conv, force=True, reason=reason)
                self.memory.update_personas(conv, persona_map)
            else:
                result = self.memory.observe(conv, persona_map, reason=reason, threshold=threshold)
            self.bus.publish({
                "type": "memory.updated",
                "conversation_id": conv_id,
                "stats": self.memory.stats(conv),
                "changed": bool(result.get("updated")),
            })
        except Exception as exc:
            self.bus.publish({"type": "toast", "level": "error", "message": f"记忆更新失败：{truncate(exc, 160)}"})

    def memory_snapshot(self, conv_id: str, preview_persona_id: str = "", query: str = "", *, include_graph: bool = False) -> dict[str, Any]:
        conv = self._require(conv_id)
        persona_map = self._persona_map()
        payload = self.memory.snapshot(
            conv,
            persona_map,
            preview_persona_id=preview_persona_id,
            query=query,
        )
        payload["participants"] = [
            {"id": p.get("id"), "name": p.get("name"), "emoji": p.get("emoji"), "color": p.get("color")}
            for p in self._participants(conv)
        ]
        if include_graph:
            graph = getattr(self.memory, "graph_snapshot", None)
            if callable(graph):
                payload["graph"] = graph(conv_id)
            timeline = getattr(self.memory, "timeline", None)
            if callable(timeline):
                payload["timeline"] = timeline(conv_id, conv, limit=80)
        return payload

    def build_prompt(
        self,
        conv: dict[str, Any],
        persona: dict[str, Any],
        mode: str,
        task: Optional[str],
        context_limit: Optional[int] = None,
        allow_pass: bool = False,
        host_review: bool = False,
    ) -> str:
        settings = self.store.settings()
        workspace = self._workspace(conv)
        max_messages = max(4, int(context_limit or settings.get("max_context_messages") or 28))
        messages = [
            m for m in conv.get("messages", [])
            if (m.get("meta") or {}).get("status") != "running"
        ][-max_messages:]
        lines: list[str] = []
        budget = 14000
        for msg in reversed(messages):
            content = (msg.get("content") or "").strip()
            if not content:
                continue
            if msg.get("role") == "user":
                label = "用户"
            elif msg.get("role") == "assistant":
                label = msg.get("name") or "AI"
            else:
                label = "系统"
            entry = f"[{label}] {truncate(content, 1800)}"
            if sum(len(x) + 1 for x in lines) + len(entry) > budget:
                break
            lines.append(entry)
        lines.reverse()
        transcript = "\n".join(lines) if lines else "（暂无对话，你是第一位发言者。）"
        transcript = transcript.replace("<<<TRANSCRIPT", "‹‹‹TRANSCRIPT").replace("TRANSCRIPT>>>", "TRANSCRIPT›››")
        memory_query = (task or "").strip()
        if not memory_query:
            last_user = next((m for m in reversed(conv.get("messages", [])) if m.get("role") == "user"), None)
            memory_query = str((last_user or {}).get("content") or conv.get("topic") or conv.get("title") or "")
        memory_block = self.memory_context(conv, persona, truncate(memory_query, 3000))
        memory_section = (f"【长期记忆（本地台账，可按需核对原始消息）】\n{memory_block}\n\n" if memory_block else "")

        if host_review:
            participant_lines = []
            speak_labels = {"free": "自由发言", "mention_only": "被@才发言", "self_select": "自己选择时机", "observer": "只观察"}
            for item in self._participants(conv):
                tags = [speak_labels.get(str(item.get("speak_mode") or "free"), "自由发言")]
                if item.get("is_host"):
                    tags.append("主理人")
                if item.get("can_spawn_subagents"):
                    tags.append("可派生")
                participant_lines.append(f"- {item.get('name')}｜{item.get('role')}｜{' / '.join(tags)}")
            sub_lines = []
            for sub in (conv.get("subagents") or [])[-8:]:
                sub_lines.append(f"- {sub.get('name')}｜{sub.get('role')}｜状态：{sub.get('status')}｜任务：{truncate(sub.get('task'), 300)}")
            max_agents = int(conv.get("max_agents") or 8)
            return f"""你是本场多 AI 圆桌的主理人。你不负责替其他成员发言，而是判断讨论是否缺人、缺能力、缺独立调查，并据此调整团队。

【讨论主题】
{conv.get('topic') or conv.get('title') or '（未设置）'}

{memory_section}【当前成员】
{chr(10).join(participant_lines) or "（暂无）"}

【当前子代理】
{chr(10).join(sub_lines) or "（暂无）"}

【最近讨论】
<<<TRANSCRIPT
{transcript}
TRANSCRIPT>>>

【你的任务】
1. 判断当前任务的难度、知识覆盖和成员分工是否合理。
2. 如果缺少关键能力，创建新的成员加入会议。
3. 如果成员重复或明显不适合，可以移除成员，或调整其发言模式。
4. 如果有一个足够独立、适合并行调查或实现的子任务，可以派生一个临时子代理。
5. 不要为了凑人数而加人；没有必要时可以不输出任何动作。

【输出格式】
先用 2-4 句说明你的判断，然后输出 0-2 个动作块。每个动作块必须是严格 JSON：

[[ROUNDTABLE_ACTION]]
{{"action":"add_agent","name":"性能工程师","emoji":"⚡","role":"负责定位性能瓶颈并提出可验证的优化方案。","speak_mode":"mention_only","reason":"当前缺少性能视角"}}
[[/ROUNDTABLE_ACTION]]

可用动作：
- add_agent: name, emoji, role, speak_mode(free/mention_only/self_select/observer), reason
- remove_agent: persona_id 或 name, reason
- set_speak_mode: persona_id 或 name, speak_mode, reason
- spawn_subagent: name, role, task, mode(chat/work), reason

限制：
- 当前会议最多 {max_agents} 位成员。
- 每次最多 2 个动作。
- 新增成员必须是现有成员没有覆盖的能力。
- 不要输出动作块以外的 JSON。
"""

        if mode == "work":
            task_text = task or "请根据最近的讨论，判断下一步最值得执行的工作并完成它。"
            return f"""你正在执行一个本地 Codex 工作任务。你只代表下面这个角色，不要扮演其他 AI。

【你的身份】
名字：{persona.get('name')}
角色：{persona.get('role')}
工作区：{workspace}

{memory_section}【最近的讨论】
<<<TRANSCRIPT
{transcript}
TRANSCRIPT>>>

【本次委托】
{task_text}

【执行要求】
1. 你可以使用本地工具：读写文件、运行命令、检查代码。
2. 在沙箱允许范围内尽量独立完成，不要只给建议。
3. 不要修改工作区之外的文件，不要执行破坏性操作。
4. 完成后用中文简洁汇报：做了什么、改了哪些文件、如何验证、还有什么风险。
5. 如果任务无法完成，说明阻塞点和最小下一步。
"""
        spawn_block = ""
        if persona.get("can_spawn_subagents"):
            spawn_block = """
【子代理】
如果讨论中出现一个足够独立、需要专门调查或可以并行的子任务，你可以派生一个临时子代理。格式：
[[ROUNDTABLE_ACTION]]
{"action":"spawn_subagent","name":"代码审查员","role":"负责审查边界条件和失败场景。","task":"具体要子代理完成的任务","mode":"chat"}
[[/ROUNDTABLE_ACTION]]
子代理结果会作为圆桌记录返回。每次最多派生 1 个，不要滥用。
"""
        pass_block = ""
        if allow_pass and str(persona.get("speak_mode") or "free") == "self_select":
            pass_block = """
【发言时机】
你现在有一轮发言机会，但可以自行判断是否值得发言。如果你认为现在没有必要发言，请只回复 [[PASS]]，不要写任何其他内容。只有确实能推进讨论时才发言。
"""
        return f"""你正在参加一个本地多 AI 圆桌讨论。你只代表你自己，不要替其他 AI 或用户发言。

【你的身份】
名字：{persona.get('name')}
角色：{persona.get('role')}
发言长度：尽量控制在 {persona.get('max_chars') or 500} 字以内。

{memory_section}【讨论主题】
{conv.get('topic') or conv.get('title')}

【最近的对话】
<<<TRANSCRIPT
{transcript}
TRANSCRIPT>>>

【本轮要求】
1. 直接回应最近的讨论，提出具体观点，推进问题，不要空泛复述。
2. 可以质疑别人，但要给出理由和替代方案。
3. 如果你希望某位成员接话，在回复最后写 @成员名字。
4. 这是聊天模式：不要修改文件，不要执行有副作用的命令；只读检查可以。
5. 用中文回复，不要加“作为 AI”这类套话。
{pass_block}{spawn_block}
"""

    def _is_resume_failure(self, result: RunResult) -> bool:
        blob = ((result.error or "") + "\n" + (result.stderr or "")).lower()
        needles = ["session", "thread", "rollout", "not found", "no such", "trusted directory", "resume"]
        return not result.text and any(n in blob for n in needles)

    def run_turn(
        self,
        conv_id: str,
        persona_id: str,
        mode: str = "chat",
        task: Optional[str] = None,
        source: str = "manual",
        stop_event: Optional[threading.Event] = None,
        pause_event: Optional[threading.Event] = None,
        persona_override: Optional[dict[str, Any]] = None,
        context_limit: Optional[int] = None,
        restore_recipient: Optional[str] = None,
        allow_pass: bool = False,
        host_review: bool = False,
    ) -> dict[str, Any]:
        conv = self._require(conv_id)
        persona = persona_override or self._persona(persona_id)
        prompt_msg = next((m for m in reversed(conv.get("messages", [])) if m.get("role") == "user"), None)
        prompt_message_id = (prompt_msg or {}).get("id")
        prompt_text = ((prompt_msg or {}).get("content") or "").strip()
        with self._lock:
            if self._active_turns.get(conv_id):
                raise RuntimeError("当前会话已有任务在执行，请稍候或先停止。")
            self._active_turns[conv_id] = True
            stop_event = stop_event or threading.Event()
            pause_event = pause_event or threading.Event()
            self._stop_events[conv_id] = stop_event
            self._pause_events[conv_id] = pause_event
            self._current[conv_id] = {
                "persona_id": persona_id,
                "persona_name": persona["name"],
                "mode": mode,
                "paused": False,
                "message_id": None,
                "prompt_message_id": prompt_message_id,
                "prompt": prompt_text,
                "work": mode == "work",
                "restore_prompt": source == "manual" and bool(prompt_text),
                "restore_recipient": restore_recipient or persona_id,
            }
        self._publish_run(conv_id)

        meta: dict[str, Any] = {
            "status": "running",
            "mode": mode,
            "source": source,
            "model": persona.get("model") or self.store.settings().get("default_model") or "inherit",
            "events": [],
            "usage": {},
            "thread_id": None,
            "duration": 0,
            "error": None,
            "task": task,
            "kind": "host_review" if host_review else None,
            "actions": [],
            "speak_mode": persona.get("speak_mode") or "free",
            "prompt_message_id": prompt_message_id,
            "workspace": self._workspace(conv),
            "persona_snapshot": (
                {
                    key: persona.get(key)
                    for key in (
                        "id",
                        "name",
                        "emoji",
                        "color",
                        "role",
                        "model",
                        "fallback_provider",
                        "fallback_model",
                        "reasoning_effort",
                        "max_chars",
                        "can_delegate",
                        "provider",
                        "gemini_model",
                        "gemini_fallback_model",
                        "gemini_thinking",
                        "file_permissions",
                        "require_approval",
                    )
                }
                if persona_override
                else None
            ),
        }
        message = self.store.add_message(
            conv_id,
            role="assistant",
            persona_id=persona_id,
            name=persona["name"],
            content="",
            meta=meta,
        )
        self.bus.publish({"type": "message.added", "conversation_id": conv_id, "message": message})
        mid = message["id"]
        with self._lock:
            if self._current.get(conv_id):
                self._current[conv_id]["message_id"] = mid
        tool_events: list[dict[str, Any]] = []
        final_text = ""

        def patch_meta(status: Optional[str] = None) -> None:
            meta["events"] = list(tool_events)
            if status:
                meta["status"] = status
            updated = self.store.patch_message(conv_id, mid, content=final_text, meta=copy.deepcopy(meta))
            if updated:
                self.bus.publish({"type": "message.updated", "conversation_id": conv_id, "message": updated})

        def on_event(event: dict[str, Any]) -> None:
            nonlocal final_text
            etype = event.get("type")
            if etype == "tool":
                tool = event.get("tool") or {}
                tid = tool.get("id")
                idx = None
                if tid:
                    for i, existing in enumerate(tool_events):
                        if existing.get("id") == tid and existing.get("kind") == tool.get("kind"):
                            idx = i
                            break
                if idx is None:
                    tool_events.append(tool)
                else:
                    tool_events[idx] = tool
                if tool.get("kind") == "file":
                    self._record_file_changes(conv_id, tool, mid, persona.get("name") or "")
                patch_meta()
                self.bus.publish({"type": "turn.event", "conversation_id": conv_id, "message_id": mid, "event": event})
            elif etype == "assistant_text":
                final_text = event.get("text") or final_text
                patch_meta("streaming")
            elif etype == "usage":
                meta["usage"] = event.get("usage") or {}
                patch_meta()
            elif etype == "thread":
                meta["thread_id"] = event.get("thread_id")
                patch_meta()
            elif etype in ("thinking", "error", "item"):
                self.bus.publish({"type": "turn.event", "conversation_id": conv_id, "message_id": mid, "event": event})

        try:
            conv = self._require(conv_id)
            prompt = self.build_prompt(conv, persona, mode, task, context_limit=context_limit, allow_pass=allow_pass, host_review=host_review)
            provider = str(persona.get("provider") or "codex").lower()
            workspace = self._workspace(conv)
            model = (persona.get("model") or self.store.settings().get("default_model") or "").strip()
            sandbox = "read-only" if mode == "chat" else persona_work_sandbox(persona, self.store.settings())
            execution_mode = f"{sandbox}|approval={int(bool(persona.get('require_approval') and mode == 'work'))}"
            role_hash = hashlib.sha1(
                (str(persona.get("name")) + "|" + str(persona.get("role"))).encode("utf-8")
            ).hexdigest()[:12]
            resume_id = None

            if provider == "gemini_web":
                gemini_model = str(persona.get("gemini_model") or "").strip()
                gemini_session = self.store.get_session(conv_id, persona_id, "gemini_web")
                if gemini_session and gemini_session.get("role_hash") != role_hash:
                    self.store.clear_session(conv_id, persona_id, "gemini_web")
                    gemini_session = None
                result = run_gemini(
                    prompt,
                    persona,
                    float(self.store.settings().get("turn_timeout") or 300),
                    on_event,
                    session=(gemini_session or {}).get("session"),
                    settings=self.store.settings(),
                    stop_event=stop_event,
                    pause_event=pause_event,
                )
                if result.session:
                    self.store.set_session(
                        conv_id,
                        persona_id,
                        "gemini_web",
                        {
                            "session": result.session,
                            "model": gemini_model,
                            "role_hash": role_hash,
                            "updated_at": now_iso(),
                        },
                    )
                meta["provider"] = "gemini_web"
                session_meta = result.session or {}
                mode_label = session_meta.get("mode_label") or gemini_model or "Gemini 网页"
                if session_meta.get("thinking_label"):
                    mode_label = f"{mode_label} · 思考 {session_meta['thinking_label']}"
                meta["model"] = mode_label
                meta["thread_id"] = session_meta.get("url") or session_meta.get("cid")
            else:
                session = self.store.get_session(conv_id, persona_id, mode)
                if session and (
                    session.get("role_hash") != role_hash
                    or (session.get("model") or "") != model
                    or session.get("workspace") != workspace
                    or (
                        session.get("execution_mode")
                        and session.get("execution_mode") != execution_mode
                    )
                ):
                    self.store.clear_session(conv_id, persona_id, mode)
                    session = None

                resume_id = (session or {}).get("thread_id")
                with self._codex_sem:
                    result = self.runner.run(
                        prompt,
                        persona,
                        mode,
                        resume_id,
                        stop_event,
                        on_event,
                        workspace=workspace,
                        pause_event=pause_event,
                        approval_callback=lambda payload: self._wait_for_approval(conv_id, mid, payload, stop_event),
                    )
                    if resume_id and self._is_resume_failure(result):
                        self.store.clear_session(conv_id, persona_id, mode)
                        on_event({"type": "thinking", "text": "原 Codex 线程不可用，已自动创建新线程重试。"})
                        result = self.runner.run(
                            prompt,
                            persona,
                            mode,
                            None,
                            stop_event,
                            on_event,
                            workspace=workspace,
                            pause_event=pause_event,
                            approval_callback=lambda payload: self._wait_for_approval(conv_id, mid, payload, stop_event),
                        )
                meta["provider"] = "codex"
                meta["model"] = model or "inherit"
                meta["thread_id"] = result.thread_id or resume_id

            primary_target_id = model if provider == "codex" else str(persona.get("gemini_model") or "").strip()
            fallback_target = self._fallback_target(persona, provider, primary_target_id)
            if result.error and fallback_target and self._fallback_allowed(result, stop_event, tool_events):
                target_provider, target_id = fallback_target
                if mode == "work" and target_provider == "gemini_web":
                    meta["fallback_skipped_reason"] = "work_mode_requires_codex"
                    on_event({"type": "thinking", "text": "主模型失败；工作模式不使用 Gemini 文本模型兜底，避免把未执行的本地任务误报为完成。"})
                else:
                    primary_error = str(result.error or "")
                    primary_label = str(meta.get("model") or model or "inherit")
                    on_event({"type": "thinking", "text": f"主模型失败，正在切换全模型兜底：{target_provider} / {target_id}"})
                    final_text = ""
                    if target_provider == "codex":
                        fallback_persona = copy.deepcopy(persona)
                        fallback_persona["model"] = target_id
                        fallback_persona["reasoning_effort"] = str(persona.get("fallback_reasoning_effort") or "").strip() or self._fallback_reasoning_effort(
                            target_id, str(persona.get("reasoning_effort") or "")
                        )
                        self.store.clear_session(conv_id, persona_id, mode)
                        with self._codex_sem:
                            result = self.runner.run(
                                prompt,
                                fallback_persona,
                                mode,
                                None,
                                stop_event,
                                on_event,
                                workspace=workspace,
                                pause_event=pause_event,
                                approval_callback=lambda payload: self._wait_for_approval(conv_id, mid, payload, stop_event),
                            )
                        meta["provider"] = "codex"
                        meta["model"] = target_id or "inherit"
                        meta["thread_id"] = result.thread_id
                        if result.thread_id:
                            self.store.set_session(
                                conv_id,
                                persona_id,
                                mode,
                                {
                                    "thread_id": result.thread_id,
                                    "model": target_id,
                                    "role_hash": role_hash,
                                    "workspace": workspace,
                                    "execution_mode": execution_mode,
                                    "updated_at": now_iso(),
                                },
                            )
                    else:
                        fallback_persona = copy.deepcopy(persona)
                        fallback_persona["gemini_model"] = target_id
                        fallback_persona["gemini_thinking"] = str(persona.get("fallback_gemini_thinking") or "").strip()
                        result = run_gemini(
                            prompt,
                            fallback_persona,
                            float(self.store.settings().get("turn_timeout") or 300),
                            on_event,
                            session=None,
                            settings=self.store.settings(),
                            stop_event=stop_event,
                            pause_event=pause_event,
                        )
                        meta["provider"] = "gemini_web"
                        session_meta = result.session or {}
                        mode_label = session_meta.get("mode_label") or target_id or "Gemini 网页"
                        if session_meta.get("thinking_label"):
                            mode_label = f"{mode_label} · 思考 {session_meta['thinking_label']}"
                        meta["model"] = mode_label
                        meta["thread_id"] = session_meta.get("url") or session_meta.get("cid")
                        if result.session:
                            self.store.set_session(
                                conv_id,
                                persona_id,
                                "gemini_web",
                                {
                                    "session": result.session,
                                    "model": target_id,
                                    "role_hash": role_hash,
                                    "updated_at": now_iso(),
                                },
                            )
                    meta["fallback_used"] = True
                    meta["fallback_from"] = primary_label
                    meta["fallback_provider"] = target_provider
                    meta["fallback_model"] = target_id
                    if result.error:
                        result.error = f"主模型失败：{primary_error}；兜底模型（{target_provider} / {target_id}）也失败：{result.error}"
            raw_text = result.text or final_text
            actions = extract_roundtable_actions(raw_text) if (host_review or persona.get("can_spawn_subagents")) else []
            cleaned_text = strip_roundtable_actions(raw_text)
            if actions and not cleaned_text:
                cleaned_text = "（主理人已完成评估，并提交团队调整。）" if host_review else "（已提交子代理任务。）"
            final_text = cleaned_text or raw_text
            meta["actions"] = actions
            if host_review:
                meta["kind"] = "host_review"
            pass_text = (result.text or "").strip().strip("[] ").upper()
            if (
                allow_pass
                and not result.error
                and str(persona.get("speak_mode") or "free") == "self_select"
                and pass_text in {"PASS", "SKIP", "跳过", "不发言"}
            ):
                self.store.delete_messages(conv_id, [mid])
                self.bus.publish({"type": "message.deleted", "conversation_id": conv_id, "message_id": mid})
                self.bus.publish({"type": "agent.skipped", "conversation_id": conv_id, "persona_name": persona["name"]})
                return {
                    "id": mid,
                    "role": "assistant",
                    "persona_id": persona_id,
                    "name": persona["name"],
                    "content": "",
                    "created_at": now_iso(),
                    "meta": {"status": "skipped", "mode": mode, "source": source},
                }
            stopped = bool(result.error and "已停止" in result.error)
            meta.update(
                {
                    "status": "stopped" if stopped else ("done" if result.text and not result.error else "error"),
                    "usage": result.usage,
                    "duration": result.duration,
                    "error": "已停止，可重新生成或修改提示词后重发。" if stopped else result.error,
                    "events": list(tool_events),
                    "stderr": truncate(result.stderr, 3000) if result.error else "",
                    "finished_at": now_iso(),
                }
            )
            if provider != "gemini_web" and result.thread_id:
                self.store.set_session(
                    conv_id,
                    persona_id,
                    mode,
                    {
                        "thread_id": result.thread_id,
                        "model": model,
                        "role_hash": role_hash,
                        "workspace": workspace,
                        "execution_mode": execution_mode,
                        "updated_at": now_iso(),
                    },
                )
            if not final_text:
                final_text = "" if result.error else "（没有返回内容）"
            updated = self.store.patch_message(conv_id, mid, content=final_text, meta=meta)
            self.store.save()
            if updated:
                self.bus.publish({"type": "message.updated", "conversation_id": conv_id, "message": updated})
                if result.error:
                    self.bus.publish({"type": "toast", "level": "error", "message": f"{persona['name']}：{truncate(result.error, 180)}"})
            if not result.error:
                self._memory_after_turn(conv_id, "host_review" if host_review else f"turn_{mode}", force=host_review)
            return updated or message
        except Exception as exc:
            meta.update({"status": "error", "error": str(exc), "events": list(tool_events), "finished_at": now_iso()})
            updated = self.store.patch_message(conv_id, mid, content=final_text or "", meta=meta)
            self.store.save()
            if updated:
                self.bus.publish({"type": "message.updated", "conversation_id": conv_id, "message": updated})
            raise
        finally:
            with self._lock:
                self._active_turns[conv_id] = False
                self._current.pop(conv_id, None)
                if not self._auto_running.get(conv_id):
                    self._stop_events.pop(conv_id, None)
                    self._pause_events.pop(conv_id, None)
            self._publish_run(conv_id)

    def _mentioned_persona(
        self,
        participants: list[dict[str, Any]],
        text: str,
        exclude_id: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        text = text or ""
        best: Optional[dict[str, Any]] = None
        best_pos: Optional[int] = None
        for persona in sorted(participants, key=lambda item: len(item.get("name") or ""), reverse=True):
            if exclude_id and persona.get("id") == exclude_id:
                continue
            name = persona.get("name") or ""
            if not name:
                continue
            pos = text.find("@" + name)
            if pos >= 0 and (best_pos is None or pos < best_pos):
                best = persona
                best_pos = pos
        return best

    def start_auto(self, conv_id: str, rounds: int = 1, delay: Optional[float] = None) -> dict[str, Any]:
        conv = self._require(conv_id)
        participants = self._participants(conv)
        if len(participants) < 2:
            raise RuntimeError("至少需要 2 位成员才能开始自由对话。")
        rotation = [
            p for p in participants
            if str(p.get("speak_mode") or "free") in {"free", "self_select"}
        ]
        if not rotation:
            raise RuntimeError("没有可自动发言的成员。请把至少一位成员设为「自由发言」或「自己选择发言时机」。")
        with self._lock:
            if self._auto_running.get(conv_id) or self._active_turns.get(conv_id):
                raise RuntimeError("这个会话已经在运行。")
            self._auto_running[conv_id] = True
            stop_event = threading.Event()
            pause_event = threading.Event()
            self._stop_events[conv_id] = stop_event
            self._pause_events[conv_id] = pause_event
        self._publish_run(conv_id)

        def loop() -> None:
            try:
                turns_done = 0
                rotation_index = 0
                rounds_done = 0
                spoken_this_round: set[str] = set()
                max_turns = max(1, int(rounds)) * max(1, len(rotation)) + 24
                settings = self.store.settings()
                wait_seconds = float(delay if delay is not None else settings.get("turn_delay") or 1.0)

                last = conv.get("messages", [])[-1] if conv.get("messages") else None
                pending = self._mentioned_persona(participants, (last or {}).get("content") or "") if (last or {}).get("role") == "user" else None

                while rounds_done < max(1, int(rounds)) and turns_done < max_turns and not stop_event.is_set():
                    while pause_event.is_set() and not stop_event.is_set():
                        time.sleep(0.2)
                    if stop_event.is_set():
                        break
                    current_conv = self._require(conv_id)
                    current_participants = self._participants(current_conv)
                    if not current_participants:
                        break
                    current_ids = {p["id"] for p in current_participants}

                    forced = False
                    if pending and pending.get("id") in current_ids:
                        persona = next(p for p in current_participants if p["id"] == pending["id"])
                        pending = None
                        forced = True
                    else:
                        persona = None
                        for _ in range(len(rotation) + 1):
                            if rounds_done >= max(1, int(rounds)):
                                break
                            candidate = rotation[rotation_index % len(rotation)]
                            if candidate["id"] in spoken_this_round:
                                rotation_index += 1
                                if rotation_index % len(rotation) == 0:
                                    rounds_done += 1
                                    spoken_this_round.clear()
                                continue
                            rotation_index += 1
                            if rotation_index % len(rotation) == 0:
                                rounds_done += 1
                                spoken_this_round.clear()
                            spoken_this_round.add(candidate["id"])
                            persona = next((p for p in current_participants if p["id"] == candidate["id"]), None)
                            break
                        if not persona:
                            break

                    try:
                        message = self.run_turn(
                            conv_id,
                            persona["id"],
                            mode="chat",
                            source="auto",
                            stop_event=stop_event,
                            pause_event=pause_event,
                            allow_pass=not forced,
                        )
                        turns_done += 1
                        rotation_ids = {p["id"] for p in rotation}
                        if forced and persona["id"] in rotation_ids:
                            spoken_this_round.add(persona["id"])
                        actions = (message.get("meta") or {}).get("actions") or []
                        if actions:
                            self._execute_actions(conv_id, persona, actions)
                            current_participants = self._participants(self._require(conv_id))
                        pending = self._mentioned_persona(
                            current_participants,
                            message.get("content") or "",
                            exclude_id=persona["id"],
                        )
                    except Exception as exc:
                        self.bus.publish({"type": "toast", "level": "error", "message": f"自由对话中止：{truncate(exc, 200)}"})
                        break
                    if stop_event.wait(max(0.0, wait_seconds)):
                        break
            finally:
                with self._lock:
                    self._auto_running[conv_id] = False
                    self._stop_events.pop(conv_id, None)
                    self._pause_events.pop(conv_id, None)
                self._publish_run(conv_id)
                self.bus.publish({"type": "conversation.changed", "conversation_id": conv_id})

        threading.Thread(target=loop, daemon=True, name=f"roundtable-{conv_id}").start()
        return {"ok": True, "participants": len(participants), "rounds": rounds, "rotation": len(rotation)}

    def _run_async(
        self,
        conv_id: str,
        persona_id: str,
        mode: str,
        task: Optional[str],
        source: str,
        persona_override: Optional[dict[str, Any]] = None,
        context_limit: Optional[int] = None,
        restore_recipient: Optional[str] = None,
    ) -> None:
        def worker() -> None:
            try:
                message = self.run_turn(
                    conv_id,
                    persona_id,
                    mode=mode,
                    task=task,
                    source=source,
                    persona_override=persona_override,
                    context_limit=context_limit,
                    restore_recipient=restore_recipient,
                )
                actions = (message.get("meta") or {}).get("actions") or []
                if actions:
                    actor = persona_override or self._persona(persona_id)
                    self._execute_actions(conv_id, actor, actions)
            except Exception as exc:
                self.bus.publish({"type": "toast", "level": "error", "message": truncate(exc, 240)})
                self.bus.publish({"type": "conversation.changed", "conversation_id": conv_id})

        threading.Thread(target=worker, daemon=True).start()

    def send_message(
        self,
        conv_id: str,
        content: str,
        recipient: str = "all",
        work: bool = False,
        respond: bool = True,
    ) -> dict[str, Any]:
        content = (content or "").strip()
        if not content:
            raise ValueError("消息不能为空。")
        conv = self._require(conv_id)
        participants = self._participants(conv)
        if not participants:
            raise RuntimeError("会话没有可用成员。")
        if recipient != "all" and not any(p["id"] == recipient for p in participants):
            raise ValueError("指定的成员不在本会话中。")
        if recipient == "all" and work:
            raise ValueError("派活模式需要指定一位成员。")

        user_message = self.store.add_message(
            conv_id,
            role="user",
            persona_id=None,
            name="你",
            content=content,
            meta={"kind": "delegation" if work else "chat", "recipient": recipient},
        )
        self.bus.publish({"type": "message.added", "conversation_id": conv_id, "message": user_message})
        if not respond:
            return user_message
        if self.run_state(conv_id).get("running"):
            return user_message

        if recipient == "all":
            self.start_auto(conv_id, rounds=1)
        else:
            target = next((p for p in participants if p["id"] == recipient), None)
            if work and target and (target.get("provider") or "codex").lower() == "gemini_web":
                proxy = self._gemini_proxy(target)
                self._run_async(
                    conv_id,
                    proxy["id"],
                    "work",
                    content,
                    "manual",
                    persona_override=proxy,
                    restore_recipient=target["id"],
                )
            else:
                self._run_async(conv_id, recipient, "work" if work else "chat", content if work else None, "manual")
        return user_message

    def delegate(self, conv_id: str, persona_id: str, task: str) -> dict[str, Any]:
        task = (task or "").strip()
        if not task:
            raise ValueError("任务不能为空。")
        persona = self._persona(persona_id)
        self._require(conv_id)
        user_message = self.store.add_message(
            conv_id,
            role="user",
            persona_id=None,
            name="你",
            content=f"【委托给 {persona['name']}】\n{task}",
            meta={"kind": "delegation", "target_persona_id": persona_id},
        )
        self.bus.publish({"type": "message.added", "conversation_id": conv_id, "message": user_message})
        if (persona.get("provider") or "codex").lower() == "gemini_web":
            proxy = self._gemini_proxy(persona)
            self._run_async(conv_id, proxy["id"], "work", task, "delegate", persona_override=proxy)
        else:
            self._run_async(conv_id, persona_id, "work", task, "delegate")
        return user_message

    def handoff(self, conv_id: str, instruction: str = "") -> dict[str, Any]:
        self._require(conv_id)
        if self.run_state(conv_id).get("running"):
            raise RuntimeError("当前会话正在运行，请先停止或等它完成，再交给 Codex。")
        instruction = (instruction or "").strip()
        persona = {
            "id": "__codex__",
            "name": "Codex 执行者",
            "emoji": "⚡",
            "color": "#8ef0c0",
            "role": "你负责接手多 AI 圆桌的讨论，把共识落成实际改动。优先执行而不是继续讨论。",
            "model": "",
            "max_chars": 800,
            "can_delegate": True,
        }
        task = """这是多 AI 圆桌的完整讨论记录。请以 Codex 执行者的身份接手：
1. 先判断当前已经达成了什么共识、还有哪些关键缺口。
2. 直接在工作区执行下一步最有价值的改动，不要只给建议。
3. 如果讨论内容不足以决定，先做最小范围的只读检查，再执行。
4. 完成后汇报：做了什么、改了哪些文件、如何验证、下一步建议。
"""
        if instruction:
            task += f"\n用户补充要求：{instruction}\n"
        user_message = self.store.add_message(
            conv_id,
            role="user",
            persona_id=None,
            name="你",
            content="【交给 Codex 接手】\n" + (instruction or "请接手整场讨论并继续执行下一步。"),
            meta={"kind": "handoff"},
        )
        self.bus.publish({"type": "message.added", "conversation_id": conv_id, "message": user_message})
        self._memory_after_turn(conv_id, "handoff", force=True)
        self._run_async(
            conv_id,
            "__codex__",
            "work",
            task,
            "handoff",
            persona_override=persona,
            context_limit=80,
        )
        return user_message
    def pause(self, conv_id: str) -> dict[str, Any]:
        with self._lock:
            event = self._pause_events.get(conv_id)
            if not event:
                raise RuntimeError("当前没有正在运行的任务。")
            event.set()
            current = self._current.setdefault(conv_id, {})
            current["paused"] = True
        self._publish_run(conv_id)
        self.bus.publish({"type": "toast", "level": "info", "message": "任务已暂停。"})
        return {"ok": True, "paused": True}

    def resume(self, conv_id: str) -> dict[str, Any]:
        with self._lock:
            event = self._pause_events.get(conv_id)
            if not event:
                raise RuntimeError("当前没有可继续的任务。")
            event.clear()
            current = self._current.setdefault(conv_id, {})
            current["paused"] = False
        self._publish_run(conv_id)
        self.bus.publish({"type": "toast", "level": "ok", "message": "任务已继续。"})
        return {"ok": True, "paused": False}

    def delete_message(self, conv_id: str, message_id: str, cascade: bool = True) -> dict[str, Any]:
        conv = self._require(conv_id)
        if self.run_state(conv_id).get("running"):
            raise RuntimeError("会话正在运行，请先暂停或停止后再删除消息。")
        messages = conv.get("messages", [])
        index = next((i for i, m in enumerate(messages) if m.get("id") == message_id), -1)
        if index < 0:
            raise KeyError("消息不存在")
        message = messages[index]
        if message.get("role") == "system":
            raise ValueError("系统消息不能删除。")
        ids = [message_id]
        if cascade and message.get("role") == "user":
            j = index + 1
            while j < len(messages) and messages[j].get("role") == "assistant":
                ids.append(messages[j]["id"])
                j += 1
        deleted = self.store.delete_messages(conv_id, ids)
        for item in deleted:
            meta = item.get("meta") or {}
            persona_id = item.get("persona_id")
            if item.get("role") == "assistant" and persona_id:
                self.store.clear_session(conv_id, persona_id, meta.get("mode") or "chat")
                self.store.clear_session(conv_id, persona_id, "gemini_web")
            if meta.get("kind") == "subagent" and meta.get("subagent_id"):
                with self.store._lock:
                    current = self._require(conv_id)
                    current["subagents"] = [s for s in (current.get("subagents") or []) if s.get("id") != meta.get("subagent_id")]
                    self.store.save()
            self.bus.publish({"type": "message.deleted", "conversation_id": conv_id, "message_id": item["id"]})
            try:
                self.memory.purge_message(conv_id, item["id"])
            except Exception:
                pass
        if deleted:
            self._purge_file_changes(conv_id, [item["id"] for item in deleted])
            self.bus.publish({"type": "memory.updated", "conversation_id": conv_id, "stats": self.memory.stats(self._require(conv_id))})
        self.bus.publish({"type": "conversation.changed", "conversation_id": conv_id})
        return {"ok": True, "deleted_ids": [item["id"] for item in deleted]}

    def regenerate(self, conv_id: str, message_id: str) -> dict[str, Any]:
        conv = self._require(conv_id)
        if self.run_state(conv_id).get("running"):
            raise RuntimeError("会话正在运行，请先暂停或停止后再重新生成。")
        messages = conv.get("messages", [])
        index = next((i for i, m in enumerate(messages) if m.get("id") == message_id), -1)
        if index < 0:
            raise KeyError("消息不存在")
        message = messages[index]
        if message.get("role") != "assistant":
            raise ValueError("只能重新生成 AI 回复。")
        user_message = None
        for j in range(index - 1, -1, -1):
            if messages[j].get("role") == "user":
                user_message = messages[j]
                break
        if not user_message:
            raise ValueError("找不到这条回复对应的用户提示词。")
        meta = message.get("meta") or {}
        mode = meta.get("mode") or "chat"
        persona_id = message.get("persona_id") or "__codex__"
        persona = self.store.get_persona(persona_id)
        override = None
        snapshot = meta.get("persona_snapshot")
        if not persona and snapshot:
            persona = {**snapshot, "id": persona_id}
            override = persona
        if not persona and persona_id == "__codex__":
            persona = {
                "id": "__codex__",
                "name": "Codex 执行者",
                "emoji": "⚡",
                "color": "#8ef0c0",
                "role": "你负责接手多 AI 圆桌的讨论，把共识落成实际改动。优先执行而不是继续讨论。",
                "model": "",
                "max_chars": 800,
                "can_delegate": True,
            }
            override = persona
        if not persona:
            raise KeyError("这条回复对应的成员已不存在。")

        self.store.delete_messages(conv_id, [message_id])
        self.bus.publish({"type": "message.deleted", "conversation_id": conv_id, "message_id": message_id})
        try:
            self.memory.purge_message(conv_id, message_id)
        except Exception:
            pass
        self._purge_file_changes(conv_id, [message_id])
        self.store.clear_session(conv_id, persona_id, mode)
        self.store.clear_session(conv_id, persona_id, "gemini_web")
        self._run_async(
            conv_id,
            persona_id,
            mode,
            user_message.get("content") if mode == "work" else None,
            "regenerate",
            persona_override=override,
        )
        return {"ok": True, "deleted_message_id": message_id, "prompt": user_message.get("content")}

    def _cleanup_stopped(self, conv_id: str, user_message_id: Optional[str], assistant_message_id: Optional[str]) -> None:
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            if not self.run_state(conv_id).get("running"):
                break
            time.sleep(0.2)
        try:
            conv = self._require(conv_id)
            messages = conv.get("messages", [])
            assistant = next((m for m in messages if m.get("id") == assistant_message_id), None)
            if assistant and (assistant.get("meta") or {}).get("status") == "done":
                return
            ids = [mid for mid in (assistant_message_id, user_message_id) if mid]
            deleted = self.store.delete_messages(conv_id, ids)
            for item in deleted:
                meta = item.get("meta") or {}
                persona_id = item.get("persona_id")
                if item.get("role") == "assistant" and persona_id:
                    self.store.clear_session(conv_id, persona_id, meta.get("mode") or "chat")
                    self.store.clear_session(conv_id, persona_id, "gemini_web")
                self.bus.publish({"type": "message.deleted", "conversation_id": conv_id, "message_id": item["id"]})
                try:
                    self.memory.purge_message(conv_id, item["id"])
                except Exception:
                    pass
            if deleted:
                self._purge_file_changes(conv_id, [item["id"] for item in deleted])
                self.bus.publish({"type": "memory.updated", "conversation_id": conv_id, "stats": self.memory.stats(self._require(conv_id))})
                self.bus.publish({"type": "conversation.changed", "conversation_id": conv_id})
        except Exception:
            pass

    def _host_note(self, conv_id: str, text: str, action: str, payload: Optional[dict[str, Any]] = None) -> None:
        message = self.store.add_message(
            conv_id,
            role="system",
            name="主理人",
            content=text,
            meta={"kind": "host_action", "action": action, **(payload or {})},
        )
        self.bus.publish({"type": "message.added", "conversation_id": conv_id, "message": message})

    def add_participant(self, conv_id: str, persona_id: str) -> dict[str, Any]:
        conv = self._require(conv_id)
        if self._active_turns.get(conv_id) or self._auto_running.get(conv_id):
            raise RuntimeError("会话正在运行，请先暂停或停止后再调整成员。")
        persona = self._persona(persona_id)
        with self.store._lock:
            conv = self._require(conv_id)
            ids = conv.setdefault("participant_ids", [])
            if persona_id not in ids:
                if len(ids) >= int(conv.get("max_agents") or 8):
                    raise RuntimeError("会议成员已达到上限")
                ids.append(persona_id)
                conv["updated_at"] = now_iso()
                self.store.save()
        self.bus.publish({"type": "conversation.changed", "conversation_id": conv_id})
        return {"ok": True, "persona": persona}

    def remove_participant(self, conv_id: str, persona_id: str) -> dict[str, Any]:
        conv = self._require(conv_id)
        if self._active_turns.get(conv_id) or self._auto_running.get(conv_id):
            raise RuntimeError("会话正在运行，请先暂停或停止后再调整成员。")
        persona = self.store.get_persona(persona_id)
        with self.store._lock:
            conv = self._require(conv_id)
            ids = conv.get("participant_ids") or []
            if persona_id not in ids:
                raise KeyError("成员不在当前圆桌")
            if len(ids) <= 1:
                raise RuntimeError("圆桌至少保留 1 位成员")
            conv["participant_ids"] = [pid for pid in ids if pid != persona_id]
            conv["sessions"] = {
                key: value for key, value in (conv.get("sessions") or {}).items()
                if not key.startswith(str(persona_id) + ":")
            }
            conv["updated_at"] = now_iso()
            self.store.save()
        self.bus.publish({"type": "conversation.changed", "conversation_id": conv_id})
        return {"ok": True, "persona": persona}

    def host_review(self, conv_id: str, from_auto: bool = False) -> dict[str, Any]:
        conv = self._require(conv_id)
        participants = self._participants(conv)
        host = next((p for p in participants if p.get("is_host")), None)
        if not host:
            raise RuntimeError("当前圆桌还没有主理人。请先编辑一位成员并勾选「设为主理人」。")
        if self._active_turns.get(conv_id) or (not from_auto and self._auto_running.get(conv_id)):
            raise RuntimeError("当前会话正在运行，请先暂停或停止后再让主理人评估。")
        message = self.run_turn(conv_id, host["id"], mode="chat", source="host", host_review=True)
        actions = (message.get("meta") or {}).get("actions") or []
        if actions:
            self._execute_actions(conv_id, host, actions)
        self._memory_after_turn(conv_id, "host_review", force=True)
        return message

    def _execute_actions(self, conv_id: str, actor: dict[str, Any], actions: list[dict[str, Any]]) -> None:
        if not actions:
            return
        is_host = bool(actor.get("is_host"))
        limit = 2 if is_host else 1
        for action in actions[:limit]:
            try:
                kind = action.get("action")
                if kind == "add_agent" and is_host:
                    self._action_add_agent(conv_id, actor, action)
                elif kind == "remove_agent" and is_host:
                    self._action_remove_agent(conv_id, actor, action)
                elif kind == "set_speak_mode" and is_host:
                    self._action_set_speak_mode(conv_id, actor, action)
                elif kind == "spawn_subagent" and (is_host or actor.get("can_spawn_subagents")):
                    self._spawn_subagent(conv_id, actor, action)
            except Exception as exc:
                self.bus.publish({"type": "toast", "level": "error", "message": f"主理人动作失败：{truncate(exc, 200)}"})

    def _action_add_agent(self, conv_id: str, host: dict[str, Any], action: dict[str, Any]) -> None:
        conv = self._require(conv_id)
        name = str(action.get("name") or "").strip()[:40]
        role = str(action.get("role") or "").strip()
        if not name or not role:
            raise ValueError("新增成员需要 name 和 role")
        if len(conv.get("participant_ids") or []) >= int(conv.get("max_agents") or 8):
            raise RuntimeError("会议成员已达到上限")
        existing_names = {str(p.get("name") or "").strip().lower() for p in self.store.list_personas()}
        if name.lower() in existing_names:
            raise RuntimeError(f"成员名字重复：{name}")
        speak_mode = str(action.get("speak_mode") or "mention_only").lower()
        if speak_mode not in {"free", "mention_only", "self_select", "observer"}:
            speak_mode = "mention_only"
        palette = ["#c96442", "#3f7d5b", "#b9853f", "#7b6bb0", "#4f7f9e", "#a65b7a"]
        persona = self.store.upsert_persona(
            {
                "id": None,
                "name": name,
                "emoji": str(action.get("emoji") or "✦")[:8],
                "color": palette[len(conv.get("participant_ids") or []) % len(palette)],
                "role": role,
                "provider": "codex",
                "model": "",
                "reasoning_effort": "",
                "speak_mode": speak_mode,
                "is_host": False,
                "can_spawn_subagents": False,
                "can_delegate": True,
                "max_chars": 500,
            }
        )
        with self.store._lock:
            conv = self._require(conv_id)
            if persona["id"] not in conv["participant_ids"]:
                conv["participant_ids"].append(persona["id"])
            conv.setdefault("host_log", []).append(
                {"time": now_iso(), "actor": host.get("name"), "action": "add_agent", "name": name, "reason": action.get("reason") or ""}
            )
            conv["host_log"] = conv["host_log"][-50:]
            conv["updated_at"] = now_iso()
            self.store.save()
        reason = str(action.get("reason") or "").strip()
        self._host_note(conv_id, f"主理人新增成员：{name}。{('原因：' + reason) if reason else ''}", "add_agent", {"persona_id": persona["id"]})
        self.bus.publish({"type": "conversation.changed", "conversation_id": conv_id})

    def _action_remove_agent(self, conv_id: str, host: dict[str, Any], action: dict[str, Any]) -> None:
        conv = self._require(conv_id)
        target = None
        wanted_id = action.get("persona_id")
        wanted_name = str(action.get("name") or "").strip().lower()
        for pid in conv.get("participant_ids") or []:
            persona = self.store.get_persona(pid)
            if not persona:
                continue
            if wanted_id and persona["id"] == wanted_id:
                target = persona
                break
            if wanted_name and str(persona.get("name") or "").strip().lower() == wanted_name:
                target = persona
                break
        if not target:
            raise KeyError("要移除的成员不存在")
        if target.get("is_host"):
            raise RuntimeError("不能移除主理人")
        with self.store._lock:
            conv["participant_ids"] = [pid for pid in conv["participant_ids"] if pid != target["id"]]
            conv["sessions"] = {
                key: value for key, value in (conv.get("sessions") or {}).items()
                if not key.startswith(str(target["id"]) + ":")
            }
            conv.setdefault("host_log", []).append(
                {"time": now_iso(), "actor": host.get("name"), "action": "remove_agent", "name": target["name"], "reason": action.get("reason") or ""}
            )
            conv["host_log"] = conv["host_log"][-50:]
            conv["updated_at"] = now_iso()
            self.store.save()
        self._host_note(conv_id, f"主理人移出会议：{target['name']}。{('原因：' + str(action.get('reason') or '')) if action.get('reason') else ''}", "remove_agent", {"persona_id": target["id"]})
        self.bus.publish({"type": "conversation.changed", "conversation_id": conv_id})

    def _action_set_speak_mode(self, conv_id: str, host: dict[str, Any], action: dict[str, Any]) -> None:
        conv = self._require(conv_id)
        speak_mode = str(action.get("speak_mode") or "").lower()
        if speak_mode not in {"free", "mention_only", "self_select", "observer"}:
            raise ValueError("无效的 speak_mode")
        target = None
        wanted_id = action.get("persona_id")
        wanted_name = str(action.get("name") or "").strip().lower()
        for pid in conv.get("participant_ids") or []:
            persona = self.store.get_persona(pid)
            if not persona:
                continue
            if (wanted_id and persona["id"] == wanted_id) or (wanted_name and str(persona.get("name") or "").lower() == wanted_name):
                target = persona
                break
        if not target:
            raise KeyError("要调整的成员不存在")
        self.store.upsert_persona({**target, "speak_mode": speak_mode})
        with self.store._lock:
            conv.setdefault("host_log", []).append(
                {"time": now_iso(), "actor": host.get("name"), "action": "set_speak_mode", "name": target["name"], "speak_mode": speak_mode, "reason": action.get("reason") or ""}
            )
            conv["host_log"] = conv["host_log"][-50:]
            conv["updated_at"] = now_iso()
            self.store.save()
        labels = {"free": "自由发言", "mention_only": "被@才发言", "self_select": "自己选择时机", "observer": "只观察"}
        self._host_note(conv_id, f"主理人调整 {target['name']} 的发言模式为「{labels[speak_mode]}」。", "set_speak_mode", {"persona_id": target["id"], "speak_mode": speak_mode})
        self.bus.publish({"type": "conversation.changed", "conversation_id": conv_id})

    def _spawn_subagent(self, conv_id: str, parent: dict[str, Any], action: dict[str, Any]) -> None:
        conv = self._require(conv_id)
        existing = conv.get("subagents") or []
        if len(existing) >= 8:
            raise RuntimeError("子代理数量已达到上限")
        name = str(action.get("name") or "子代理").strip()[:40]
        role = str(action.get("role") or "独立完成父代理分配的调查或实现任务。").strip()
        task = str(action.get("task") or "").strip()
        if not task:
            raise ValueError("子代理缺少 task")
        mode = str(action.get("mode") or "chat").lower()
        if mode not in {"chat", "work"}:
            mode = "chat"
        sid = new_id("sa")
        parent_name = parent.get("name") or "AI"
        sub_persona = {
            "id": f"sub-{sid}",
            "name": name,
            "emoji": "◌",
            "color": "#7b6bb0",
            "role": role,
            "provider": "codex",
            "model": "",
            "reasoning_effort": "",
            "speak_mode": "free",
            "is_host": False,
            "can_spawn_subagents": False,
            "can_delegate": False,
            "max_chars": 800,
        }
        record = {
            "id": sid,
            "parent_persona_id": parent.get("id"),
            "parent_name": parent_name,
            "name": name,
            "role": role,
            "task": task,
            "mode": mode,
            "status": "running",
            "result": "",
            "error": None,
            "created_at": now_iso(),
            "finished_at": None,
        }
        with self.store._lock:
            conv.setdefault("subagents", []).append(record)
            conv.setdefault("host_log", []).append(
                {"time": now_iso(), "actor": parent_name, "action": "spawn_subagent", "name": name, "reason": action.get("reason") or ""}
            )
            conv["host_log"] = conv["host_log"][-50:]
            conv["updated_at"] = now_iso()
            self.store.save()
        message = self.store.add_message(
            conv_id,
            role="assistant",
            persona_id=sub_persona["id"],
            name=f"{parent_name} · 子代理",
            content="",
            meta={
                "kind": "subagent",
                "status": "running",
                "subagent_id": sid,
                "parent_persona_id": parent.get("id"),
                "task": task,
                "mode": mode,
                "model": "codex",
            },
        )
        self.bus.publish({"type": "message.added", "conversation_id": conv_id, "message": message})
        self.bus.publish({"type": "subagent.updated", "conversation_id": conv_id, "subagent": record})

        tool_events: list[dict[str, Any]] = []

        def on_event(event: dict[str, Any]) -> None:
            if event.get("type") == "tool":
                tool_events.append(event.get("tool") or {})
            self.bus.publish({"type": "turn.event", "conversation_id": conv_id, "message_id": message["id"], "event": event})

        prompt = self.build_prompt(conv, sub_persona, mode, task, context_limit=28)
        if mode == "chat":
            prompt = f"【子代理任务】\n{task}\n\n" + prompt
        workspace = self._workspace(conv)
        stop_event = self._stop_events.get(conv_id) or threading.Event()
        result = None
        try:
            with self._codex_sem:
                result = self.runner.run(
                    prompt,
                    sub_persona,
                    mode,
                    None,
                    stop_event,
                    on_event,
                    workspace=workspace,
                    pause_event=self._pause_events.get(conv_id),
                    approval_callback=lambda payload: self._wait_for_approval(conv_id, message["id"], payload, stop_event),
                )
            status = "done" if result.text and not result.error else "error"
            meta = {
                "kind": "subagent",
                "status": status,
                "subagent_id": sid,
                "parent_persona_id": parent.get("id"),
                "task": task,
                "mode": mode,
                "model": "codex",
                "duration": result.duration,
                "usage": result.usage,
                "events": tool_events,
                "error": result.error,
                "finished_at": now_iso(),
            }
            updated = self.store.patch_message(conv_id, message["id"], content=result.text or "", meta=meta)
            if updated:
                self.bus.publish({"type": "message.updated", "conversation_id": conv_id, "message": updated})
        except Exception as exc:
            result = None
            self.store.patch_message(
                conv_id,
                message["id"],
                content="",
                meta={"kind": "subagent", "status": "error", "subagent_id": sid, "task": task, "mode": mode, "error": str(exc), "finished_at": now_iso()},
            )
        finally:
            with self.store._lock:
                conv = self._require(conv_id)
                for item in conv.setdefault("subagents", []):
                    if item.get("id") == sid:
                        item["status"] = "done" if result and result.text and not result.error else "error"
                        item["result"] = (result.text if result else "")[:4000]
                        item["error"] = result.error if result else "子代理执行失败"
                        item["finished_at"] = now_iso()
                conv["updated_at"] = now_iso()
                self.store.save()
            self.bus.publish({"type": "subagent.updated", "conversation_id": conv_id, "subagent": next((x for x in self._require(conv_id).get("subagents", []) if x.get("id") == sid), record)})
            self.bus.publish({"type": "conversation.changed", "conversation_id": conv_id})

    def stop(self, conv_id: str) -> dict[str, Any]:
        with self._lock:
            event = self._stop_events.get(conv_id)
            pause = self._pause_events.get(conv_id)
            if pause:
                pause.clear()
            current = dict(self._current.get(conv_id) or {})
            if event:
                event.set()
            for item in self._approvals.values():
                if item.get("conversation_id") == conv_id:
                    item["decision"] = "cancel"
                    item["event"].set()
        result: dict[str, Any] = {"ok": True}
        if current.get("restore_prompt") and current.get("prompt"):
            result.update(
                {
                    "restore_prompt": True,
                    "prompt": current.get("prompt"),
                    "recipient": current.get("restore_recipient") or current.get("persona_id"),
                    "work": bool(current.get("work")),
                    "user_message_id": current.get("prompt_message_id"),
                    "assistant_message_id": current.get("message_id"),
                }
            )
            threading.Thread(
                target=self._cleanup_stopped,
                args=(conv_id, current.get("prompt_message_id"), current.get("message_id")),
                daemon=True,
            ).start()
        self.bus.publish({"type": "toast", "level": "info", "message": "正在停止当前任务…"})
        return result

    def bootstrap(self) -> dict[str, Any]:
        snapshot = self.store.snapshot()
        snapshot["run_states"] = self.run_state()
        snapshot["pending_approvals"] = self.pending_approvals()
        snapshot["engine"] = {
            "app_dir": str(APP_DIR),
            "state_file": str(STATE_FILE),
            "memory_dir": str(self.memory.root),
            "memory_phase": getattr(self.memory, "phase", 1),
            "python": sys_version(),
        }
        snapshot["models"] = read_codex_models(self.store.settings())
        snapshot["gemini"] = gemini_status()
        snapshot["gemini_login"] = self.gemini_login.status()
        snapshot["gemini_modes"] = cached_gemini_modes()
        return snapshot


def sys_version() -> str:
    import sys
    return sys.version.split()[0]
