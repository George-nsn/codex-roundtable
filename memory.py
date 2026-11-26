"""Local long-term memory for Codex Roundtable.

Phase 1 stores human-readable JSON ledgers:
  data/memory/<conversation_id>/summary.json
  data/memory/<conversation_id>/personas/<persona_id>.json
  data/memory/<conversation_id>/pins.json
  data/memory/<conversation_id>/events.jsonl

Higher phases add a SQLite FTS index and a time-aware retrieval graph. The
original conversation remains the source of truth; memory is a compressed,
inspectable projection that can be edited or deleted by the user.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Optional


MEMORY_VERSION = 1
DEFAULT_BUDGETS = {
    "summary": 4000,
    "persona": 1800,
    "pins": 2000,
    "recall": 2600,
}

DECISION_HINTS = (
    "决定", "确定", "拍板", "结论", "采用", "选择", "方案定为", "最终方案",
    "建议使用", "建议采用", "就这样", "就这么办", "优先做", "先做",
)
QUESTION_HINTS = (
    "？", "?", "待确认", "未解决", "需要确认", "是否", "能否", "如何", "为什么",
    "怎么", "何时", "谁负责", "待定", "todo", "待办", "下一步", "风险是",
)
CONSTRAINT_HINTS = (
    "必须", "不能", "不得", "禁止", "限制", "约束", "只允许", "兼容", "预算",
    "安全", "隐私", "性能要求", "截止", "deadline", "不允许", "务必",
)
COMMITMENT_HINTS = (
    "我会", "我将", "我负责", "我来", "我继续", "我下一步", "我会继续",
    "承诺", "保证", "接下来我", "由我", "我处理", "我补",
)
TASK_HINTS = (
    "todo", "待办", "下一步", "后续", "需要", "还要", "待补", "待验证",
    "待测试", "需要验证", "需要补", "待实现", "行动计划",
)
FACT_HINTS = (
    "是", "有", "需要", "风险", "数据", "事实", "结论", "发现", "实现", "支持",
    "原因", "问题", "现状", "结果", "证据", "指标", "依赖", "假设", "验证",
)
NOISE_HINTS = (
    "作为 ai", "作为AI", "好的", "收到", "谢谢", "同意", "明白", "没问题",
    "让我", "我们可以", "大家好",
)


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _safe_component(value: Any) -> str:
    text = re.sub(r"[^0-9A-Za-z_.-]+", "_", str(value or "")).strip("._")
    if not text or text in {".", ".."}:
        raise ValueError("非法记忆路径标识")
    return text[:120]


def _norm_key(text: Any) -> str:
    value = str(text or "").lower()
    return re.sub(r"[\s\W_]+", "", value, flags=re.UNICODE)[:240]


def _hash_id(kind: str, text: str) -> str:
    digest = hashlib.sha1((kind + "|" + _norm_key(text)).encode("utf-8")).hexdigest()[:12]
    return f"{kind}-{digest}"


def _trim(text: Any, limit: int) -> str:
    value = "" if text is None else str(text)
    if len(value) <= limit:
        return value
    return value[: max(0, limit - 1)].rstrip() + "…"


def _dedupe_texts(values: Iterable[Any]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        text = str(value or "").strip()
        key = _norm_key(text)
        if not text or not key or key in seen:
            continue
        seen.add(key)
        result.append(text)
    return result


def _clean_for_analysis(text: str) -> str:
    value = str(text or "")
    value = re.sub(r"```.*?```", " ", value, flags=re.S)
    value = re.sub(r"`([^`]{1,80})`", lambda m: "「" + m.group(1) + "」", value)
    value = re.sub(r"!\[[^\]]*\]\([^)]+\)", " ", value)
    value = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", value)
    value = re.sub(r"https?://\S+", " ", value)
    value = re.sub(r"[#>*_~|]+", " ", value)
    return value.strip()


def split_sentences(text: str, limit: int = 18) -> list[str]:
    cleaned = _clean_for_analysis(text)
    parts = re.split(r"(?<=[。！？!?；;])|\n+", cleaned)
    result: list[str] = []
    for part in parts:
        sentence = re.sub(r"^[\s\-–—•·\d.、)）]+", "", part or "").strip()
        if len(sentence) < 8 or len(sentence) > 420:
            continue
        low = sentence.lower()
        if any(noise in low for noise in NOISE_HINTS):
            continue
        result.append(sentence)
        if len(result) >= limit:
            break
    return result


def _contains_any(text: str, hints: Iterable[str]) -> bool:
    low = (text or "").lower()
    return any(str(hint).lower() in low for hint in hints)


def _item(kind: str, text: str, message: dict[str, Any], *, status: str = "accepted", persona: Optional[str] = None) -> dict[str, Any]:
    mid = str(message.get("id") or "")
    return {
        "id": _hash_id(kind, text),
        "kind": kind,
        "text": _trim(text, 500),
        "status": status,
        "pinned": False,
        "manual": False,
        "source_message_ids": [mid] if mid else [],
        "persona_name": persona or message.get("name") or "",
        "created_at": message.get("created_at") or now_iso(),
        "updated_at": now_iso(),
        "mentions": 1,
    }


def _normalize_item(value: Any, kind: str) -> Optional[dict[str, Any]]:
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        return {
            "id": _hash_id(kind, text),
            "kind": kind,
            "text": _trim(text, 500),
            "status": "accepted",
            "pinned": False,
            "manual": True,
            "source_message_ids": [],
            "persona_name": "用户编辑",
            "created_at": now_iso(),
            "updated_at": now_iso(),
            "mentions": 1,
        }
    if not isinstance(value, dict):
        return None
    text = str(value.get("text") or "").strip()
    if not text:
        return None
    return {
        "id": str(value.get("id") or _hash_id(kind, text)),
        "kind": kind,
        "text": _trim(text, 500),
        "status": str(value.get("status") or "accepted"),
        "pinned": bool(value.get("pinned")),
        "manual": bool(value.get("manual", True)),
        "source_message_ids": [str(x) for x in (value.get("source_message_ids") or []) if x],
        "persona_name": str(value.get("persona_name") or "用户编辑"),
        "created_at": value.get("created_at") or now_iso(),
        "updated_at": value.get("updated_at") or now_iso(),
        "mentions": int(value.get("mentions") or 1),
    }


def merge_items(existing: list[dict[str, Any]], additions: list[dict[str, Any]], limit: int = 40) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    index: dict[str, dict[str, Any]] = {}
    for raw in existing or []:
        if not isinstance(raw, dict):
            continue
        text = str(raw.get("text") or "").strip()
        key = _norm_key(text)
        if not key:
            continue
        item = dict(raw)
        item.setdefault("id", _hash_id(str(item.get("kind") or "memory"), text))
        item.setdefault("source_message_ids", [])
        item.setdefault("status", "accepted")
        item.setdefault("pinned", False)
        item.setdefault("manual", False)
        index[key] = item
        merged.append(item)
    for addition in additions or []:
        text = str(addition.get("text") or "").strip()
        key = _norm_key(text)
        if not key:
            continue
        if key in index:
            item = index[key]
            sources = list(item.get("source_message_ids") or [])
            for mid in addition.get("source_message_ids") or []:
                if mid and mid not in sources:
                    sources.append(mid)
            item["source_message_ids"] = sources[-100:]
            item["mentions"] = int(item.get("mentions") or 1) + 1
            item["updated_at"] = now_iso()
            if item.get("status") == "proposed" and addition.get("status") == "accepted":
                item["status"] = "accepted"
            if addition.get("pinned"):
                item["pinned"] = True
        else:
            index[key] = addition
            merged.append(addition)
    pinned = [x for x in merged if x.get("pinned")]
    rest = [x for x in merged if not x.get("pinned")]
    keep = max(0, int(limit) - len(pinned))
    rest = rest[-keep:] if keep else []
    return rest + pinned


class MemoryManager:
    """File-backed memory projection with deterministic extraction."""

    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.phase = 3

    # ---------- paths / io ----------

    def conv_dir(self, conv_id: str) -> Path:
        return self.root / _safe_component(conv_id)

    def persona_dir(self, conv_id: str) -> Path:
        return self.conv_dir(conv_id) / "personas"

    def _summary_path(self, conv_id: str) -> Path:
        return self.conv_dir(conv_id) / "summary.json"

    def _pins_path(self, conv_id: str) -> Path:
        return self.conv_dir(conv_id) / "pins.json"

    def _persona_path(self, conv_id: str, persona_id: str) -> Path:
        return self.persona_dir(conv_id) / (_safe_component(persona_id) + ".json")

    @staticmethod
    def _read_json(path: Path, default: Any) -> Any:
        try:
            if not path.exists():
                return default
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return default

    @staticmethod
    def _write_json(path: Path, value: Any) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + f".tmp-{os.getpid()}-{threading.get_ident()}")
        tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)

    def ensure(self, conv_id: str, conv: Optional[dict[str, Any]] = None) -> None:
        with self._lock:
            self.conv_dir(conv_id).mkdir(parents=True, exist_ok=True)
            self.persona_dir(conv_id).mkdir(parents=True, exist_ok=True)
            if not self._summary_path(conv_id).exists():
                self._write_json(self._summary_path(conv_id), self._default_summary(conv_id, conv))
            if not self._pins_path(conv_id).exists():
                self._write_json(self._pins_path(conv_id), [])

    def _default_summary(self, conv_id: str, conv: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        return {
            "version": MEMORY_VERSION,
            "conversation_id": conv_id,
            "topic": str((conv or {}).get("topic") or ""),
            "summary": "",
            "summary_manual": False,
            "key_points": [],
            "decisions": [],
            "open_questions": [],
            "constraints": [],
            "glossary": [],
            "covered_message_ids": [],
            "last_summarized_message_id": "",
            "last_summarized_at": "",
            "pending_messages": 0,
            "message_count": 0,
            "dirty": False,
            "created_at": now_iso(),
            "updated_at": now_iso(),
        }

    def load_summary(self, conv_id: str, conv: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        self.ensure(conv_id, conv)
        with self._lock:
            data = self._read_json(self._summary_path(conv_id), self._default_summary(conv_id, conv))
            if not isinstance(data, dict):
                data = self._default_summary(conv_id, conv)
            base = self._default_summary(conv_id, conv)
            for key, value in base.items():
                data.setdefault(key, value)
            data["version"] = MEMORY_VERSION
            return data

    def save_summary(self, conv_id: str, summary: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            summary["updated_at"] = now_iso()
            self._write_json(self._summary_path(conv_id), summary)
            return summary

    def _log_event(self, conv_id: str, event: str, detail: Optional[dict[str, Any]] = None) -> None:
        path = self.conv_dir(conv_id) / "events.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            if path.exists() and path.stat().st_size > 2_000_000:
                path.replace(self.conv_dir(conv_id) / f"events-{int(time.time())}.jsonl")
            record = {"time": now_iso(), "event": event, **(detail or {})}
            with path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception:
            pass

    def read_events(self, conv_id: str, limit: int = 80) -> list[dict[str, Any]]:
        path = self.conv_dir(conv_id) / "events.jsonl"
        if not path.exists():
            return []
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[-max(1, limit):]
            result = []
            for line in lines:
                try:
                    value = json.loads(line)
                    if isinstance(value, dict):
                        result.append(value)
                except Exception:
                    continue
            return result
        except Exception:
            return []

    # ---------- search index (Phase 2) ----------

    def _index_path(self, conv_id: str) -> Path:
        return self.conv_dir(conv_id) / "index.sqlite"

    @staticmethod
    def _query_tokens(text: str) -> list[str]:
        raw = str(text or "").lower()
        tokens: list[str] = []
        for word in re.findall(r"[a-z0-9_+#.-]{2,}", raw):
            if word not in tokens:
                tokens.append(word)
        for run in re.findall(r"[\u4e00-\u9fff]+", raw):
            if len(run) == 1:
                if run not in tokens:
                    tokens.append(run)
                continue
            for i in range(len(run) - 1):
                token = run[i:i + 2]
                if token not in tokens:
                    tokens.append(token)
        return tokens[:80]

    def _search_text(self, content: str) -> str:
        tokens = self._query_tokens(content)
        # Keep the original for display and add CJK bigrams for FTS matching.
        return str(content or "") + " " + " ".join(tokens)

    def _vectorize(self, text: str) -> tuple[dict[str, float], float]:
        counts: dict[str, int] = {}
        for token in self._query_tokens(text):
            counts[token] = counts.get(token, 0) + 1
        vector: dict[str, float] = {}
        for token, count in counts.items():
            digest = hashlib.sha1(token.encode("utf-8")).digest()
            index = int.from_bytes(digest[:4], "big") % 512
            sign = 1.0 if digest[4] % 2 else -1.0
            vector[str(index)] = vector.get(str(index), 0.0) + sign * (1.0 + math.log1p(count))
        norm = math.sqrt(sum(value * value for value in vector.values()))
        return vector, norm

    @staticmethod
    def _cosine(left: dict[str, float], left_norm: float, right: dict[str, float], right_norm: float) -> float:
        if not left_norm or not right_norm:
            return 0.0
        if len(left) > len(right):
            left, right = right, left
        dot = sum(value * float(right.get(key, 0.0)) for key, value in left.items())
        return max(-1.0, min(1.0, dot / (left_norm * right_norm)))

    def _connect_index(self, conv_id: str) -> sqlite3.Connection:
        path = self._index_path(conv_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(path), timeout=20)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS memory_docs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            conversation_id TEXT NOT NULL,
            message_id TEXT NOT NULL,
            persona_id TEXT,
            role TEXT,
            name TEXT,
            content TEXT,
            search_text TEXT,
            created_at TEXT,
            UNIQUE(conversation_id, message_id)
        );
        CREATE INDEX IF NOT EXISTS idx_memory_docs_conv ON memory_docs(conversation_id);
        CREATE TABLE IF NOT EXISTS memory_vectors (
            conversation_id TEXT NOT NULL,
            message_id TEXT NOT NULL,
            vector_json TEXT NOT NULL,
            norm REAL NOT NULL,
            updated_at TEXT,
            PRIMARY KEY(conversation_id, message_id)
        );
        CREATE INDEX IF NOT EXISTS idx_memory_vectors_conv ON memory_vectors(conversation_id);
        CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(
            content,
            search_text,
            content='memory_docs',
            content_rowid='id',
            tokenize='unicode61'
        );
        CREATE TRIGGER IF NOT EXISTS memory_docs_ai AFTER INSERT ON memory_docs BEGIN
            INSERT INTO memory_fts(rowid, content, search_text) VALUES (new.id, new.content, new.search_text);
        END;
        CREATE TRIGGER IF NOT EXISTS memory_docs_ad AFTER DELETE ON memory_docs BEGIN
            INSERT INTO memory_fts(memory_fts, rowid, content, search_text) VALUES ('delete', old.id, old.content, old.search_text);
        END;
        CREATE TRIGGER IF NOT EXISTS memory_docs_au AFTER UPDATE ON memory_docs BEGIN
            INSERT INTO memory_fts(memory_fts, rowid, content, search_text) VALUES ('delete', old.id, old.content, old.search_text);
            INSERT INTO memory_fts(rowid, content, search_text) VALUES (new.id, new.content, new.search_text);
        END;
        """)
        conn.commit()
        return conn

    def sync_index(self, conv: dict[str, Any], *, force: bool = False) -> dict[str, Any]:
        conv_id = str(conv.get("id") or "")
        if not conv_id:
            return {"docs": 0}
        messages = self.meeting_messages(conv)
        with self._lock:
            conn = self._connect_index(conv_id)
            try:
                existing = {
                    str(row["message_id"]): row
                    for row in conn.execute("SELECT id, message_id FROM memory_docs WHERE conversation_id = ?", (conv_id,))
                }
                wanted = {str(m.get("id")) for m in messages}
                for mid, row in existing.items():
                    if mid not in wanted:
                        conn.execute("DELETE FROM memory_docs WHERE id = ?", (row["id"],))
                for message in messages:
                    mid = str(message.get("id") or "")
                    if not mid:
                        continue
                    content = str(message.get("content") or "")
                    conn.execute(
                        """INSERT INTO memory_docs(conversation_id, message_id, persona_id, role, name, content, search_text, created_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                           ON CONFLICT(conversation_id, message_id) DO UPDATE SET
                             persona_id=excluded.persona_id, role=excluded.role, name=excluded.name,
                             content=excluded.content, search_text=excluded.search_text, created_at=excluded.created_at""",
                        (
                            conv_id,
                            mid,
                            message.get("persona_id"),
                            message.get("role"),
                            message.get("name"),
                            content,
                            self._search_text(content),
                            message.get("created_at"),
                        ),
                    )
                existing_vectors = {
                    str(row["message_id"]) for row in conn.execute(
                        "SELECT message_id FROM memory_vectors WHERE conversation_id = ?", (conv_id,)
                    )
                }
                for mid in existing_vectors - wanted:
                    conn.execute("DELETE FROM memory_vectors WHERE conversation_id = ? AND message_id = ?", (conv_id, mid))
                for message in messages:
                    mid = str(message.get("id") or "")
                    if not mid:
                        continue
                    vector, norm = self._vectorize(str(message.get("content") or ""))
                    conn.execute(
                        """INSERT INTO memory_vectors(conversation_id, message_id, vector_json, norm, updated_at)
                           VALUES (?, ?, ?, ?, ?)
                           ON CONFLICT(conversation_id, message_id) DO UPDATE SET
                             vector_json=excluded.vector_json, norm=excluded.norm, updated_at=excluded.updated_at""",
                        (conv_id, mid, json.dumps(vector, ensure_ascii=False), norm, now_iso()),
                    )
                conn.commit()
                count = int(conn.execute("SELECT COUNT(*) FROM memory_docs WHERE conversation_id = ?", (conv_id,)).fetchone()[0])
                vector_count = int(conn.execute("SELECT COUNT(*) FROM memory_vectors WHERE conversation_id = ?", (conv_id,)).fetchone()[0])
                return {"docs": count, "vectors": vector_count, "messages": len(messages)}
            finally:
                conn.close()

    def index_stats(self, conv_id: str) -> dict[str, Any]:
        try:
            conn = self._connect_index(conv_id)
            try:
                count = int(conn.execute("SELECT COUNT(*) FROM memory_docs WHERE conversation_id = ?", (conv_id,)).fetchone()[0])
                vectors = int(conn.execute("SELECT COUNT(*) FROM memory_vectors WHERE conversation_id = ?", (conv_id,)).fetchone()[0])
                return {"docs": count, "vectors": vectors, "sqlite": "FTS5", "index_file": str(self._index_path(conv_id))}
            finally:
                conn.close()
        except Exception:
            return {"docs": 0, "sqlite": "unavailable"}

    def remove_indexed_message(self, conv_id: str, message_id: str) -> None:
        try:
            conn = self._connect_index(conv_id)
            try:
                conn.execute("DELETE FROM memory_docs WHERE conversation_id = ? AND message_id = ?", (conv_id, message_id))
                conn.commit()
            finally:
                conn.close()
        except Exception:
            pass

    def _fts_search_rows(self, conv_id: str, query: str, limit: int) -> list[dict[str, Any]]:
        tokens = self._query_tokens(query)
        if not tokens:
            return []
        match = " OR ".join('"' + token.replace('"', '""') + '"' for token in tokens[:24])
        try:
            conn = self._connect_index(conv_id)
            try:
                cursor = conn.execute(
                    """SELECT d.message_id, d.persona_id, d.role, d.name, d.content, d.created_at,
                              bm25(memory_fts) AS rank
                       FROM memory_fts
                       JOIN memory_docs d ON d.id = memory_fts.rowid
                       WHERE memory_fts MATCH ? AND d.conversation_id = ?
                       ORDER BY rank
                       LIMIT ?""",
                    (match, conv_id, max(1, min(int(limit), 40))),
                )
                return [dict(row) for row in cursor.fetchall()]
            finally:
                conn.close()
        except Exception:
            return []

    def _vector_search_rows(self, conv_id: str, query: str, limit: int) -> list[dict[str, Any]]:
        query_vec, query_norm = self._vectorize(query)
        if not query_norm:
            return []
        rows: list[dict[str, Any]] = []
        try:
            conn = self._connect_index(conv_id)
            try:
                cursor = conn.execute(
                    """SELECT v.message_id, v.vector_json, v.norm, d.persona_id, d.role, d.name,
                              d.content, d.created_at
                       FROM memory_vectors v
                       JOIN memory_docs d ON d.conversation_id = v.conversation_id AND d.message_id = v.message_id
                       WHERE v.conversation_id = ?""",
                    (conv_id,),
                )
                for row in cursor.fetchall():
                    try:
                        vector = json.loads(row["vector_json"] or "{}")
                    except Exception:
                        continue
                    score = self._cosine(query_vec, query_norm, vector, float(row["norm"] or 0.0))
                    if score <= 0:
                        continue
                    item = dict(row)
                    item.pop("vector_json", None)
                    item["vector_score"] = score
                    item["rank"] = 0.0
                    rows.append(item)
            finally:
                conn.close()
        except Exception:
            return []
        rows.sort(key=lambda item: item.get("vector_score") or 0.0, reverse=True)
        return rows[: max(1, min(int(limit), 40))]

    @staticmethod
    def _recency_score(created_at: Any) -> float:
        try:
            dt = datetime.fromisoformat(str(created_at).replace("Z", "+00:00"))
            now = datetime.now().astimezone()
            age_days = max(0.0, (now - dt.astimezone(now.tzinfo)).total_seconds() / 86400.0)
            return max(0.0, min(1.0, 1.0 - age_days / 30.0))
        except Exception:
            return 0.25

    def search(self, conv_id: str, query: str, limit: int = 8, conv: Optional[dict[str, Any]] = None) -> list[dict[str, Any]]:
        """Hybrid lexical + hashed-vector retrieval, with a recency nudge."""
        query = str(query or "").strip()
        if not query:
            return []
        if conv:
            self.sync_index(conv)
        take = max(1, min(int(limit), 30))
        lexical = self._fts_search_rows(conv_id, query, take * 3)
        vector = self._vector_search_rows(conv_id, query, take * 3)
        pool: dict[str, dict[str, Any]] = {}
        for row in lexical:
            mid = str(row.get("message_id") or "")
            if not mid:
                continue
            item = dict(row)
            item["lexical_score"] = 1.0 / (1.0 + abs(float(item.get("rank") or 0.0)))
            item["vector_score"] = 0.0
            pool[mid] = item
        for row in vector:
            mid = str(row.get("message_id") or "")
            if not mid:
                continue
            item = pool.get(mid) or dict(row)
            item["vector_score"] = float(row.get("vector_score") or 0.0)
            item.setdefault("lexical_score", 0.0)
            item.setdefault("rank", 0.0)
            pool[mid] = item
        if not pool:
            # Last-resort substring fallback for unusual FTS builds.
            try:
                conn = self._connect_index(conv_id)
                try:
                    like = "%" + query.replace("%", "").replace("_", "") + "%"
                    cursor = conn.execute(
                        """SELECT message_id, persona_id, role, name, content, created_at, 0.0 AS rank
                           FROM memory_docs WHERE conversation_id = ? AND content LIKE ?
                           ORDER BY created_at DESC LIMIT ?""",
                        (conv_id, like, take),
                    )
                    for row in cursor.fetchall():
                        item = dict(row)
                        item["lexical_score"] = 0.5
                        item["vector_score"] = 0.0
                        pool[str(item.get("message_id"))] = item
                finally:
                    conn.close()
            except Exception:
                pass
        results = []
        for item in pool.values():
            lexical_score = float(item.get("lexical_score") or 0.0)
            vector_score = float(item.get("vector_score") or 0.0)
            recency = self._recency_score(item.get("created_at"))
            item["score"] = lexical_score * 0.62 + max(0.0, vector_score) * 0.9 + recency * 0.08
            item["source"] = "hybrid" if lexical_score and vector_score else ("vector" if vector_score else "fts")
            item["content"] = _trim(item.get("content"), 1600)
            results.append(item)
        results.sort(key=lambda item: item.get("score") or 0.0, reverse=True)
        return results[:take]

    # ---------- time knowledge graph (Phase 3) ----------

    def _graph_path(self, conv_id: str) -> Path:
        return self.conv_dir(conv_id) / "graph.json"

    def graph_snapshot(self, conv_id: str) -> dict[str, Any]:
        data = self._read_json(self._graph_path(conv_id), {})
        if not isinstance(data, dict):
            data = {}
        data.setdefault("version", MEMORY_VERSION)
        data.setdefault("conversation_id", conv_id)
        data.setdefault("nodes", [])
        data.setdefault("edges", [])
        data.setdefault("stats", {"nodes": len(data["nodes"]), "edges": len(data["edges"])})
        return data

    def build_graph(self, conv: dict[str, Any], persona_map: Optional[dict[str, dict[str, Any]]] = None) -> dict[str, Any]:
        conv_id = str(conv.get("id") or "")
        if not conv_id:
            return {"nodes": [], "edges": []}
        persona_map = persona_map or {}
        summary = self.load_summary(conv_id, conv)
        cards = {card.get("persona_id"): card for card in self.list_personas(conv_id, conv, persona_map)}
        messages = {str(m.get("id")): m for m in self.meeting_messages(conv)}
        nodes: dict[str, dict[str, Any]] = {}
        edges: dict[str, dict[str, Any]] = {}

        def add_node(node_id: str, node_type: str, label: str, **extra: Any) -> None:
            if not node_id or node_id in nodes:
                if node_id in nodes and extra.get("source_message_ids"):
                    old = nodes[node_id].setdefault("source_message_ids", [])
                    for mid in extra["source_message_ids"]:
                        if mid not in old:
                            old.append(mid)
                return
            nodes[node_id] = {
                "id": node_id,
                "type": node_type,
                "label": _trim(label, 300),
                "valid_from": extra.get("valid_from") or now_iso(),
                "valid_to": extra.get("valid_to"),
                "status": extra.get("status") or "active",
                "persona_id": extra.get("persona_id"),
                "persona_name": extra.get("persona_name"),
                "source_message_ids": list(dict.fromkeys(extra.get("source_message_ids") or [])),
                "updated_at": now_iso(),
            }

        def add_edge(edge_type: str, source: str, target: str, *, weight: float = 1.0, sources: Optional[list[str]] = None) -> None:
            if not source or not target or source == target or source not in nodes or target not in nodes:
                return
            edge_id = _hash_id("edge", edge_type + "|" + source + "|" + target)
            if edge_id in edges:
                edges[edge_id]["weight"] = float(edges[edge_id].get("weight") or 1.0) + weight
                return
            edges[edge_id] = {
                "id": edge_id,
                "type": edge_type,
                "from": source,
                "to": target,
                "weight": weight,
                "valid_from": now_iso(),
                "source_message_ids": list(dict.fromkeys(sources or [])),
            }

        # Participants and their visible role focus.
        for pid in conv.get("participant_ids") or []:
            persona = persona_map.get(pid) or {}
            add_node(
                "persona:" + str(pid),
                "persona",
                persona.get("name") or str(pid),
                persona_id=pid,
                persona_name=persona.get("name"),
                status="active",
            )

        # Message nodes: keep the recent window plus every memory source message.
        referenced: set[str] = set()
        for key in ("decisions", "open_questions", "constraints", "glossary"):
            for item in summary.get(key) or []:
                referenced.update(str(x) for x in (item.get("source_message_ids") or []))
        for pin in self.load_pins(conv_id):
            if pin.get("message_id"):
                referenced.add(str(pin["message_id"]))
        for mid in list(messages.keys())[-60:]:
            referenced.add(mid)
        for mid in referenced:
            message = messages.get(mid)
            if not message:
                continue
            label = f"{message.get('name') or 'AI'}：{_trim(message.get('content'), 120)}"
            add_node(
                "message:" + mid,
                "message",
                label,
                valid_from=message.get("created_at"),
                persona_id=message.get("persona_id"),
                persona_name=message.get("name"),
                source_message_ids=[mid],
            )
            if message.get("persona_id") and ("persona:" + str(message["persona_id"])) in nodes:
                add_edge("SPOKEN_BY", "message:" + mid, "persona:" + str(message["persona_id"]), sources=[mid])

        # Decisions, questions, constraints and glossary terms with source edges.
        type_map = {
            "decisions": "decision",
            "open_questions": "question",
            "constraints": "constraint",
            "glossary": "term",
        }
        for bucket, node_type in type_map.items():
            for item in summary.get(bucket) or []:
                item_id = str(item.get("id") or _hash_id(node_type, str(item.get("text") or "")))
                node_id = f"{node_type}:{item_id}"
                source_ids = [str(x) for x in (item.get("source_message_ids") or [])]
                add_node(
                    node_id,
                    node_type,
                    str(item.get("text") or ""),
                    valid_from=item.get("created_at") or item.get("updated_at"),
                    status=item.get("status") or "active",
                    persona_name=item.get("persona_name"),
                    source_message_ids=source_ids,
                )
                for mid in source_ids:
                    if ("message:" + mid) in nodes:
                        add_edge("DERIVED_FROM", node_id, "message:" + mid, sources=[mid])
                if item.get("persona_name"):
                    for pid, persona in persona_map.items():
                        if persona.get("name") == item.get("persona_name") and ("persona:" + str(pid)) in nodes:
                            add_edge("AUTHORED_BY", node_id, "persona:" + str(pid), sources=source_ids)

        # Persona memory cards become temporal fact/task nodes.
        for pid, card in cards.items():
            persona_node = "persona:" + str(pid)
            if persona_node not in nodes:
                continue
            buckets = [
                ("known_facts", "fact"),
                ("commitments", "commitment"),
                ("decisions", "persona_decision"),
                ("open_tasks", "task"),
            ]
            for bucket, node_type in buckets:
                for item in (card.get(bucket) or [])[-12:]:
                    text = str(item.get("text") or "")
                    if not text:
                        continue
                    node_id = f"{node_type}:{item.get('id') or _hash_id(node_type, text)}"
                    add_node(
                        node_id,
                        node_type,
                        text,
                        valid_from=item.get("created_at") or card.get("last_updated_at"),
                        status=item.get("status") or "active",
                        persona_id=pid,
                        persona_name=card.get("name"),
                        source_message_ids=[str(x) for x in (item.get("source_message_ids") or [])],
                    )
                    add_edge("HELD_BY", node_id, persona_node, sources=item.get("source_message_ids") or [])

        # Term mentions create lightweight semantic links over time.
        term_nodes = [node for node in nodes.values() if node.get("type") == "term"]
        for node in list(nodes.values()):
            if node.get("type") != "message":
                continue
            message = messages.get(str(node.get("id", "")).replace("message:", ""))
            if not message:
                continue
            content = str(message.get("content") or "")
            for term in term_nodes:
                label = str(term.get("label") or "")
                word = label.split("：", 1)[0].strip("「」『』` ")
                if word and word in content:
                    add_edge("MENTIONS", node["id"], term["id"], sources=[message.get("id")])

        graph = {
            "version": MEMORY_VERSION,
            "conversation_id": conv_id,
            "generated_at": now_iso(),
            "nodes": list(nodes.values()),
            "edges": list(edges.values()),
            "stats": {
                "nodes": len(nodes),
                "edges": len(edges),
                "decisions": len(summary.get("decisions") or []),
                "questions": len(summary.get("open_questions") or []),
                "constraints": len(summary.get("constraints") or []),
            },
        }
        self._write_json(self._graph_path(conv_id), graph)
        return graph

    def timeline(self, conv_id: str, conv: Optional[dict[str, Any]] = None, limit: int = 80) -> list[dict[str, Any]]:
        graph = self.graph_snapshot(conv_id)
        if conv:
            graph = self.build_graph(conv)
        nodes = graph.get("nodes") or []
        wanted = {"decision", "question", "constraint", "term", "persona_decision"}
        rows = []
        for node in nodes:
            if node.get("type") not in wanted:
                continue
            rows.append({
                "time": node.get("valid_from") or node.get("updated_at"),
                "type": node.get("type"),
                "status": node.get("status"),
                "text": node.get("label"),
                "node_id": node.get("id"),
                "source_message_ids": node.get("source_message_ids") or [],
            })
        rows.sort(key=lambda item: str(item.get("time") or ""))
        return rows[-max(1, int(limit)):]

    # ---------- message eligibility / extraction ----------

    @staticmethod
    def meeting_messages(conv: dict[str, Any]) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for message in conv.get("messages") or []:
            meta = message.get("meta") or {}
            if meta.get("kind") == "welcome":
                continue
            if message.get("role") not in {"user", "assistant"}:
                continue
            if meta.get("status") in {"running", "streaming", "error"}:
                continue
            content = str(message.get("content") or "").strip()
            if not content:
                continue
            result.append(message)
        return result

    def _extract_items(self, message: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
        text = str(message.get("content") or "")
        sentences = split_sentences(text, limit=22)
        persona = message.get("name") if message.get("role") == "assistant" else "用户"
        result: dict[str, list[dict[str, Any]]] = {
            "decisions": [],
            "open_questions": [],
            "constraints": [],
            "glossary": [],
        }
        for sentence in sentences:
            if len(result["decisions"]) < 2 and _contains_any(sentence, DECISION_HINTS):
                status = "accepted" if _contains_any(sentence, ("决定", "确定", "结论", "采用", "拍板", "最终")) else "proposed"
                result["decisions"].append(_item("decision", sentence, message, status=status, persona=persona))
            if len(result["open_questions"]) < 2 and _contains_any(sentence, QUESTION_HINTS):
                result["open_questions"].append(_item("question", sentence, message, status="open", persona=persona))
            if len(result["constraints"]) < 2 and _contains_any(sentence, CONSTRAINT_HINTS):
                result["constraints"].append(_item("constraint", sentence, message, status="accepted", persona=persona))
        terms: list[str] = []
        for match in re.finditer(r"[「『]([^」』]{2,40})[」』]|`([^`]{2,50})`", text):
            term = (match.group(1) or match.group(2) or "").strip()
            if term and term not in terms:
                terms.append(term)
        for term in terms[:4]:
            source = next((s for s in sentences if term in s), f"术语：{term}")
            result["glossary"].append(_item("glossary", f"{term}：{_trim(source, 220)}", message, persona=persona))
        return result

    def _key_point(self, message: dict[str, Any]) -> dict[str, Any]:
        content = _clean_for_analysis(str(message.get("content") or ""))
        sentences = split_sentences(content, limit=3)
        text = sentences[0] if sentences else _trim(content, 240)
        label = "用户" if message.get("role") == "user" else (message.get("name") or "AI")
        return {
            "id": str(message.get("id") or _hash_id("point", text)),
            "text": _trim(text, 280),
            "label": label,
            "message_id": message.get("id"),
            "created_at": message.get("created_at") or now_iso(),
        }

    # ---------- summary ----------

    def _render_summary(self, data: dict[str, Any]) -> str:
        lines: list[str] = []
        points = (data.get("key_points") or [])[-12:]
        if points:
            lines.append("【近期讨论】")
            for point in points:
                lines.append(f"- {point.get('label') or 'AI'}：{point.get('text') or ''}")
        decisions = [x for x in (data.get("decisions") or []) if x.get("status") in {"accepted", "proposed"}][-7:]
        if decisions:
            lines.append("【已达成的决定 / 倾向】")
            for item in decisions:
                prefix = "已定" if item.get("status") == "accepted" else "倾向"
                lines.append(f"- ({prefix}) {item.get('text')}")
        questions = [x for x in (data.get("open_questions") or []) if x.get("status") == "open"][-7:]
        if questions:
            lines.append("【未解决问题】")
            for item in questions:
                lines.append(f"- {item.get('text')}")
        constraints = (data.get("constraints") or [])[-6:]
        if constraints:
            lines.append("【约束】")
            for item in constraints:
                lines.append(f"- {item.get('text')}")
        return _trim("\n".join(lines), 3800)

    def summarize(self, conv: dict[str, Any], *, force: bool = False, reason: str = "manual") -> dict[str, Any]:
        conv_id = str(conv.get("id") or "")
        if not conv_id:
            raise ValueError("会话缺少 id")
        self.sync_index(conv)
        with self._lock:
            data = self.load_summary(conv_id, conv)
            all_messages = self.meeting_messages(conv)
            covered = set(str(x) for x in (data.get("covered_message_ids") or []))
            pending = [m for m in all_messages if str(m.get("id")) not in covered]
            data["pending_messages"] = len(pending)
            data["message_count"] = len(all_messages)
            data["topic"] = str(conv.get("topic") or data.get("topic") or "")
            if not pending:
                self.save_summary(conv_id, data)
                return {"ok": True, "updated": False, "reason": "no_pending", "pending_messages": 0, "summary": data}
            if not force and len(pending) < 8:
                self.save_summary(conv_id, data)
                return {"ok": True, "updated": False, "reason": "below_threshold", "pending_messages": len(pending), "summary": data}

            key_points = list(data.get("key_points") or [])
            buckets = {k: list(data.get(k) or []) for k in ("decisions", "open_questions", "constraints", "glossary")}
            for message in pending:
                key_points.append(self._key_point(message))
                extracted = self._extract_items(message)
                for bucket, items in extracted.items():
                    buckets[bucket].extend(items)
                covered.add(str(message.get("id")))
            data["key_points"] = key_points[-80:]
            data["decisions"] = merge_items(buckets["decisions"], [], limit=40)
            data["open_questions"] = merge_items(buckets["open_questions"], [], limit=30)
            data["constraints"] = merge_items(buckets["constraints"], [], limit=30)
            data["glossary"] = merge_items(buckets["glossary"], [], limit=40)
            data["covered_message_ids"] = list(covered)[-1200:]
            data["last_summarized_message_id"] = str(pending[-1].get("id") or "")
            data["last_summarized_at"] = now_iso()
            data["pending_messages"] = 0
            data["dirty"] = False
            if not data.get("summary_manual"):
                data["summary"] = self._render_summary(data)
            self.save_summary(conv_id, data)
            self._log_event(
                conv_id,
                "summary.updated",
                {
                    "reason": reason,
                    "message_count": len(pending),
                    "decision_count": len(data["decisions"]),
                    "question_count": len(data["open_questions"]),
                },
            )
            return {
                "ok": True,
                "updated": True,
                "reason": reason,
                "message_count": len(pending),
                "pending_messages": 0,
                "summary": data,
            }

    def rebuild(self, conv: dict[str, Any], persona_map: Optional[dict[str, dict[str, Any]]] = None) -> dict[str, Any]:
        conv_id = str(conv.get("id") or "")
        with self._lock:
            old = self.load_summary(conv_id, conv)
            manual_summary = old.get("summary") if old.get("summary_manual") else ""
            preserved = {
                key: [x for x in (old.get(key) or []) if x.get("manual") or x.get("pinned")]
                for key in ("decisions", "open_questions", "constraints", "glossary")
            }
            persona_manual: dict[str, dict[str, Any]] = {}
            for pid in (conv.get("participant_ids") or []):
                card = self.load_persona(conv_id, pid, persona_map)
                persona_manual[pid] = {
                    "notes": card.get("notes") or "",
                    "role_focus": card.get("role_focus") or "",
                    "role_focus_manual": bool(card.get("role_focus_manual")),
                    "known_facts": [x for x in (card.get("known_facts") or []) if x.get("manual") or x.get("pinned")],
                    "commitments": [x for x in (card.get("commitments") or []) if x.get("manual") or x.get("pinned")],
                    "decisions": [x for x in (card.get("decisions") or []) if x.get("manual") or x.get("pinned")],
                    "open_tasks": [x for x in (card.get("open_tasks") or []) if x.get("manual") or x.get("pinned")],
                    "relationships": [x for x in (card.get("relationships") or []) if x.get("manual") or x.get("pinned")],
                }
            fresh = self._default_summary(conv_id, conv)
            if manual_summary:
                fresh["summary"] = manual_summary
                fresh["summary_manual"] = True
            else:
                for key, items in preserved.items():
                    fresh[key] = merge_items([], items, limit=40)
            self.save_summary(conv_id, fresh)
            for pid, saved in persona_manual.items():
                card = self._default_persona(conv_id, pid, (persona_map or {}).get(pid))
                card.update(saved)
                self.save_persona(conv_id, pid, card)
            self._log_event(conv_id, "memory.rebuilt", {"persona_count": len(persona_manual)})
            result = self.summarize(conv, force=True, reason="rebuild")
            self.update_personas(conv, persona_map)
            result["personas"] = self.list_personas(conv_id, conv, persona_map)
            return result

    def patch_summary(self, conv_id: str, payload: dict[str, Any], conv: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        with self._lock:
            data = self.load_summary(conv_id, conv)
            if "summary" in payload:
                data["summary"] = _trim(str(payload.get("summary") or ""), 12000)
                data["summary_manual"] = True
            for key in ("decisions", "open_questions", "constraints", "glossary"):
                if key in payload:
                    raw_items = payload.get(key) or []
                    if isinstance(raw_items, str):
                        raw_items = [x for x in raw_items.splitlines() if x.strip()]
                    normalized = []
                    for raw in raw_items:
                        item = _normalize_item(raw, key[:-1] if key.endswith("s") else key)
                        if item:
                            normalized.append(item)
                    data[key] = merge_items(normalized, [], limit=80)
            data["dirty"] = False
            data["updated_at"] = now_iso()
            self.save_summary(conv_id, data)
            self._log_event(conv_id, "summary.edited", {"fields": sorted(payload.keys())})
            return data

    # ---------- persona cards ----------

    def _default_persona(self, conv_id: str, persona_id: str, persona: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        persona = persona or {}
        return {
            "version": MEMORY_VERSION,
            "conversation_id": conv_id,
            "persona_id": persona_id,
            "name": persona.get("name") or persona_id,
            "role_focus": _trim(persona.get("role") or "", 300),
            "role_focus_manual": False,
            "known_facts": [],
            "commitments": [],
            "decisions": [],
            "open_tasks": [],
            "relationships": [],
            "notes": "",
            "seen_message_ids": [],
            "source_message_ids": [],
            "last_updated_at": "",
            "updated_at": now_iso(),
        }

    def load_persona(self, conv_id: str, persona_id: str, persona_map: Optional[dict[str, dict[str, Any]]] = None) -> dict[str, Any]:
        self.ensure(conv_id)
        with self._lock:
            persona = (persona_map or {}).get(persona_id)
            default = self._default_persona(conv_id, persona_id, persona)
            data = self._read_json(self._persona_path(conv_id, persona_id), default)
            if not isinstance(data, dict):
                data = default
            for key, value in default.items():
                data.setdefault(key, value)
            if persona:
                data["name"] = persona.get("name") or data.get("name")
                if not data.get("role_focus_manual"):
                    data["role_focus"] = _trim(persona.get("role") or data.get("role_focus") or "", 300)
            return data

    def save_persona(self, conv_id: str, persona_id: str, card: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            card["updated_at"] = now_iso()
            self._write_json(self._persona_path(conv_id, persona_id), card)
            return card

    def list_personas(self, conv_id: str, conv: dict[str, Any], persona_map: Optional[dict[str, dict[str, Any]]] = None) -> list[dict[str, Any]]:
        return [self.load_persona(conv_id, pid, persona_map) for pid in conv.get("participant_ids") or []]

    def _persona_additions(self, message: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
        sentences = split_sentences(str(message.get("content") or ""), limit=24)
        name = message.get("name") or "AI"
        result: dict[str, list[dict[str, Any]]] = {
            "known_facts": [],
            "commitments": [],
            "decisions": [],
            "open_tasks": [],
        }
        fact_count = 0
        for sentence in sentences:
            if fact_count < 2 and len(sentence) >= 12 and _contains_any(sentence, FACT_HINTS):
                result["known_facts"].append(_item("fact", sentence, message, persona=name))
                fact_count += 1
            if len(result["commitments"]) < 2 and _contains_any(sentence, COMMITMENT_HINTS):
                result["commitments"].append(_item("commitment", sentence, message, persona=name))
            if len(result["decisions"]) < 2 and _contains_any(sentence, DECISION_HINTS):
                result["decisions"].append(_item("decision", sentence, message, persona=name))
            if len(result["open_tasks"]) < 2 and _contains_any(sentence, TASK_HINTS):
                result["open_tasks"].append(_item("task", sentence, message, persona=name))
        return result

    def update_personas(self, conv: dict[str, Any], persona_map: Optional[dict[str, dict[str, Any]]] = None, *, force: bool = False) -> list[dict[str, Any]]:
        conv_id = str(conv.get("id") or "")
        if not conv_id:
            return []
        persona_map = persona_map or {}
        messages = self.meeting_messages(conv)
        by_persona: dict[str, list[dict[str, Any]]] = {}
        for message in messages:
            pid = str(message.get("persona_id") or "")
            if pid:
                by_persona.setdefault(pid, []).append(message)
        cards: list[dict[str, Any]] = []
        for pid in conv.get("participant_ids") or []:
            card = self.load_persona(conv_id, pid, persona_map)
            seen = set(str(x) for x in card.get("seen_message_ids") or [])
            additions = {key: [] for key in ("known_facts", "commitments", "decisions", "open_tasks")}
            relationship_counts: dict[str, dict[str, Any]] = {
                str(x.get("name")): dict(x) for x in (card.get("relationships") or []) if x.get("name")
            }
            changed = False
            for message in by_persona.get(pid, []):
                mid = str(message.get("id") or "")
                if mid and mid in seen and not force:
                    continue
                extracted = self._persona_additions(message)
                for key, items in extracted.items():
                    additions[key].extend(items)
                text = str(message.get("content") or "")
                for other_id, other in persona_map.items():
                    if other_id == pid:
                        continue
                    other_name = str(other.get("name") or "")
                    if not other_name:
                        continue
                    marker = "@" + other_name
                    count = text.count(marker) + (1 if other_name in text else 0)
                    if not count:
                        continue
                    rel = relationship_counts.get(other_name) or {
                        "id": _hash_id("relationship", other_name),
                        "kind": "relationship",
                        "name": other_name,
                        "persona_id": other_id,
                        "note": _trim(str(other.get("role") or ""), 180),
                        "pinned": False,
                        "manual": False,
                        "source_message_ids": [],
                        "updated_at": now_iso(),
                        "mentions": 0,
                    }
                    rel["mentions"] = int(rel.get("mentions") or 0) + count
                    rel["updated_at"] = now_iso()
                    if mid and mid not in (rel.get("source_message_ids") or []):
                        rel.setdefault("source_message_ids", []).append(mid)
                    relationship_counts[other_name] = rel
                    changed = True
                if mid and mid not in seen:
                    seen.add(mid)
                    card.setdefault("source_message_ids", []).append(mid)
                    changed = True
            for key, items in additions.items():
                if items:
                    card[key] = merge_items(card.get(key) or [], items, limit=50 if key == "known_facts" else 35)
                    changed = True
            if relationship_counts:
                rels = list(relationship_counts.values())
                rels.sort(key=lambda x: (not x.get("pinned"), -int(x.get("mentions") or 0)))
                card["relationships"] = rels[:30]
            card["seen_message_ids"] = list(seen)[-800:]
            card["source_message_ids"] = list(dict.fromkeys(card.get("source_message_ids") or []))[-800:]
            if changed:
                card["last_updated_at"] = now_iso()
                self.save_persona(conv_id, pid, card)
            cards.append(card)
        return cards

    def patch_persona(self, conv_id: str, persona_id: str, payload: dict[str, Any], persona_map: Optional[dict[str, dict[str, Any]]] = None) -> dict[str, Any]:
        with self._lock:
            card = self.load_persona(conv_id, persona_id, persona_map)
            if "notes" in payload:
                card["notes"] = _trim(str(payload.get("notes") or ""), 5000)
            if "role_focus" in payload:
                card["role_focus"] = _trim(str(payload.get("role_focus") or ""), 500)
                card["role_focus_manual"] = True
            for key in ("known_facts", "commitments", "decisions", "open_tasks"):
                if key in payload:
                    raw_items = payload.get(key) or []
                    if isinstance(raw_items, str):
                        raw_items = [x for x in raw_items.splitlines() if x.strip()]
                    normalized = []
                    for raw in raw_items:
                        item = _normalize_item(raw, "fact" if key == "known_facts" else key[:-1])
                        if item:
                            normalized.append(item)
                    card[key] = merge_items(normalized, [], limit=80)
            self.save_persona(conv_id, persona_id, card)
            self._log_event(conv_id, "persona.edited", {"persona_id": persona_id, "fields": sorted(payload.keys())})
            return card

    # ---------- pins ----------

    def load_pins(self, conv_id: str) -> list[dict[str, Any]]:
        self.ensure(conv_id)
        with self._lock:
            data = self._read_json(self._pins_path(conv_id), [])
            return data if isinstance(data, list) else []

    def save_pins(self, conv_id: str, pins: list[dict[str, Any]]) -> None:
        with self._lock:
            self._write_json(self._pins_path(conv_id), pins[-100:])

    def pin_message(self, conv: dict[str, Any], message_id: str, note: str = "") -> dict[str, Any]:
        conv_id = str(conv.get("id") or "")
        message = next((m for m in conv.get("messages") or [] if str(m.get("id")) == str(message_id)), None)
        if not message:
            raise KeyError("消息不存在")
        pins = self.load_pins(conv_id)
        existing = next((p for p in pins if str(p.get("message_id")) == str(message_id)), None)
        if existing:
            existing["note"] = note or existing.get("note") or ""
            existing["updated_at"] = now_iso()
            self.save_pins(conv_id, pins)
            self._log_event(conv_id, "pin.updated", {"message_id": message_id})
            return existing
        pin = {
            "id": _hash_id("pin", str(message_id)),
            "message_id": str(message_id),
            "note": _trim(note, 500),
            "role": message.get("role"),
            "name": message.get("name"),
            "persona_id": message.get("persona_id"),
            "created_at": message.get("created_at"),
            "content": _trim(message.get("content") or "", 2400),
            "pinned_at": now_iso(),
            "updated_at": now_iso(),
        }
        pins.append(pin)
        self.save_pins(conv_id, pins)
        self._log_event(conv_id, "pin.added", {"message_id": message_id})
        return pin

    def unpin_message(self, conv_id: str, message_id: str) -> bool:
        pins = self.load_pins(conv_id)
        kept = [p for p in pins if str(p.get("message_id")) != str(message_id)]
        changed = len(kept) != len(pins)
        if changed:
            self.save_pins(conv_id, kept)
            self._log_event(conv_id, "pin.removed", {"message_id": message_id})
        return changed

    def is_pinned(self, conv_id: str, message_id: str) -> bool:
        return any(str(p.get("message_id")) == str(message_id) for p in self.load_pins(conv_id))

    # ---------- injection ----------

    @staticmethod
    def _summary_block(data: dict[str, Any]) -> str:
        if data.get("summary"):
            return "【会议滚动摘要】\n" + str(data["summary"])
        if data.get("key_points"):
            body = "\n".join(f"- {p.get('label')}：{p.get('text')}" for p in data["key_points"][-10:])
            return "【会议滚动摘要】\n【近期讨论】\n" + body
        return ""

    def _persona_block(self, card: dict[str, Any]) -> str:
        lines = [f"【角色长期记忆卡 · {card.get('name') or card.get('persona_id')}】"]
        if card.get("role_focus"):
            lines.append(f"角色焦点：{card.get('role_focus')}")
        labels = [
            ("known_facts", "已知事实"),
            ("commitments", "我的承诺"),
            ("decisions", "我支持的决定"),
            ("open_tasks", "我的待办"),
            ("relationships", "协作关系"),
        ]
        for key, label in labels:
            items = card.get(key) or []
            if not items:
                continue
            lines.append(f"{label}：")
            for item in items[-8:]:
                text = item.get("text") if isinstance(item, dict) else str(item)
                if not text and isinstance(item, dict):
                    text = item.get("name")
                if text:
                    lines.append(f"- {_trim(text, 220)}")
        if card.get("notes"):
            lines.append(f"备注：{_trim(card.get('notes'), 900)}")
        return "\n".join(lines)

    def _pin_block(self, pins: list[dict[str, Any]]) -> str:
        if not pins:
            return ""
        lines = ["【用户钉住的关键内容】"]
        for pin in sorted(pins, key=lambda x: str(x.get("pinned_at") or ""))[-12:]:
            label = pin.get("name") or ("用户" if pin.get("role") == "user" else "AI")
            note = f"（{pin.get('note')}）" if pin.get("note") else ""
            lines.append(f"- [{label} · {pin.get('created_at') or ''}] {note}{pin.get('content') or ''}")
        return "\n".join(lines)

    def compose_context(
        self,
        conv: dict[str, Any],
        persona: dict[str, Any],
        *,
        query: str = "",
        recall: Optional[list[dict[str, Any]]] = None,
        budgets: Optional[dict[str, int]] = None,
    ) -> dict[str, Any]:
        conv_id = str(conv.get("id") or "")
        budget = {**DEFAULT_BUDGETS, **(budgets or {})}
        summary = self.load_summary(conv_id, conv)
        pid = str(persona.get("id") or "")
        card = self.load_persona(conv_id, pid, {pid: persona})
        pins = self.load_pins(conv_id)
        summary_text = _trim(self._summary_block(summary), int(budget["summary"]))
        persona_text = _trim(self._persona_block(card), int(budget["persona"]))
        pin_text = _trim(self._pin_block(pins), int(budget["pins"]))
        recall_text = ""
        if recall:
            lines = ["【与本轮相关的历史片段】"]
            for item in recall[:10]:
                label = item.get("name") or ("用户" if item.get("role") == "user" else "AI")
                lines.append(f"- [{label} · {item.get('created_at') or ''}] {_trim(item.get('content'), 420)}")
            recall_text = _trim("\n".join(lines), int(budget["recall"]))
        parts = [x for x in (summary_text, persona_text, pin_text, recall_text) if x]
        combined = "\n\n".join(parts)
        return {
            "summary": summary_text,
            "persona": persona_text,
            "pins": pin_text,
            "recall": recall_text,
            "combined": combined,
            "stats": {
                "summary_chars": len(summary_text),
                "persona_chars": len(persona_text),
                "pins_chars": len(pin_text),
                "recall_chars": len(recall_text),
                "total_chars": len(combined),
                "budgets": budget,
            },
            "pin_ids": [p.get("message_id") for p in pins],
            "persona_id": persona.get("id"),
            "query": query,
        }

    # ---------- lifecycle ----------

    def observe(self, conv: dict[str, Any], persona_map: Optional[dict[str, dict[str, Any]]] = None, *, reason: str = "auto", threshold: int = 8) -> dict[str, Any]:
        conv_id = str(conv.get("id") or "")
        self.sync_index(conv)
        self.update_personas(conv, persona_map)
        data = self.load_summary(conv_id, conv)
        covered = set(str(x) for x in (data.get("covered_message_ids") or []))
        pending = [m for m in self.meeting_messages(conv) if str(m.get("id")) not in covered]
        data["pending_messages"] = len(pending)
        self.save_summary(conv_id, data)
        if len(pending) >= max(1, int(threshold)):
            return self.summarize(conv, force=True, reason=reason)
        return {"ok": True, "updated": False, "pending_messages": len(pending), "reason": "awaiting_threshold"}

    def purge_message(self, conv_id: str, message_id: str) -> None:
        with self._lock:
            data = self.load_summary(conv_id)
            for key in ("decisions", "open_questions", "constraints", "glossary"):
                kept = []
                for item in data.get(key) or []:
                    sources = [x for x in (item.get("source_message_ids") or []) if str(x) != str(message_id)]
                    if not sources and not item.get("manual") and not item.get("pinned"):
                        continue
                    item["source_message_ids"] = sources
                    kept.append(item)
                data[key] = kept
            data["key_points"] = [p for p in (data.get("key_points") or []) if str(p.get("message_id")) != str(message_id)]
            data["covered_message_ids"] = [x for x in (data.get("covered_message_ids") or []) if str(x) != str(message_id)]
            data["dirty"] = True
            self.save_summary(conv_id, data)
            self.save_pins(conv_id, [p for p in self.load_pins(conv_id) if str(p.get("message_id")) != str(message_id)])
            for path in self.persona_dir(conv_id).glob("*.json"):
                card = self._read_json(path, {})
                changed = False
                for key in ("known_facts", "commitments", "decisions", "open_tasks", "relationships"):
                    kept = []
                    for item in card.get(key) or []:
                        sources = [x for x in (item.get("source_message_ids") or []) if str(x) != str(message_id)]
                        if not sources and not item.get("manual") and not item.get("pinned"):
                            changed = True
                            continue
                        if len(sources) != len(item.get("source_message_ids") or []):
                            item["source_message_ids"] = sources
                            changed = True
                        kept.append(item)
                    card[key] = kept
                card["seen_message_ids"] = [x for x in (card.get("seen_message_ids") or []) if str(x) != str(message_id)]
                if changed:
                    self.save_persona(conv_id, str(card.get("persona_id") or path.stem), card)
            self.remove_indexed_message(conv_id, message_id)
            self._log_event(conv_id, "message.purged", {"message_id": message_id})

    def archive_conversation(self, conv_id: str) -> None:
        path = self.conv_dir(conv_id)
        if not path.exists():
            return
        trash = self.root / "_trash"
        trash.mkdir(parents=True, exist_ok=True)
        target = trash / f"{path.name}-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
        try:
            shutil.move(str(path), str(target))
        except Exception:
            pass

    def clear(self, conv_id: str) -> None:
        self.archive_conversation(conv_id)

    def stats(self, conv: dict[str, Any]) -> dict[str, Any]:
        conv_id = str(conv.get("id") or "")
        summary = self.load_summary(conv_id, conv)
        pins = self.load_pins(conv_id)
        messages = self.meeting_messages(conv)
        covered = {str(x) for x in (summary.get("covered_message_ids") or [])}
        pending_count = len([m for m in messages if str(m.get("id")) not in covered])
        index_stats = self.index_stats(conv_id)
        return {
            "message_count": len(messages),
            "covered_messages": len(messages) - pending_count,
            "pending_messages": pending_count,
            "decision_count": len(summary.get("decisions") or []),
            "question_count": len(summary.get("open_questions") or []),
            "constraint_count": len(summary.get("constraints") or []),
            "pin_count": len(pins),
            "last_summarized_at": summary.get("last_summarized_at") or "",
            "index_docs": int(index_stats.get("docs") or 0),
            "vector_docs": int(index_stats.get("vectors") or 0),
            "graph_nodes": len((self.graph_snapshot(conv_id).get("nodes") or [])),
            "graph_edges": len((self.graph_snapshot(conv_id).get("edges") or [])),
            "dirty": bool(summary.get("dirty")),
        }

    def snapshot(self, conv: dict[str, Any], persona_map: Optional[dict[str, dict[str, Any]]] = None, *, preview_persona_id: str = "", query: str = "") -> dict[str, Any]:
        conv_id = str(conv.get("id") or "")
        self.ensure(conv_id, conv)
        index_stats = self.sync_index(conv)
        summary = self.load_summary(conv_id, conv)
        cards = self.list_personas(conv_id, conv, persona_map)
        pins = self.load_pins(conv_id)
        graph = self.build_graph(conv, persona_map)
        timeline = self.timeline(conv_id, conv=None, limit=80)
        preview_persona = None
        if preview_persona_id:
            preview_persona = (persona_map or {}).get(preview_persona_id)
            if not preview_persona:
                preview_persona = {"id": preview_persona_id, "name": preview_persona_id, "role": ""}
        elif cards:
            first_id = cards[0].get("persona_id")
            preview_persona = (persona_map or {}).get(first_id) or {"id": first_id, "name": cards[0].get("name") or first_id, "role": ""}
        preview = self.compose_context(conv, preview_persona, query=query) if preview_persona else None
        return {
            "conversation_id": conv_id,
            "summary": summary,
            "personas": cards,
            "pins": pins,
            "pin_ids": [p.get("message_id") for p in pins],
            "stats": self.stats(conv),
            "preview": preview,
            "events": self.read_events(conv_id, 80),
            "index": index_stats,
            "graph": graph,
            "timeline": timeline,
            "phase": self.phase,
        }
