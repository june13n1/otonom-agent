"""SQLite tabanlı kalıcılık: görev kaydı, artefaktlar, olay günlüğü.

Ham web içeriği veritabanına değil, ``data/artifacts/`` altına dosya olarak
yazılır; DB yalnızca üst veriyi tutar. Böylece planlayıcı bağlamı temiz kalır ve
denetim için tam kanıt saklanır.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import sqlite3
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .config import Settings
from .state import Artifact, TaskState, TaskStatus

log = logging.getLogger("otonom.memory")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    prompt TEXT NOT NULL,
    status TEXT NOT NULL,
    state_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS artifacts (
    id TEXT PRIMARY KEY,
    task_id TEXT,
    name TEXT NOT NULL,
    mime TEXT NOT NULL,
    bytes INTEGER NOT NULL,
    path TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    created_at TEXT NOT NULL,
    meta_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_task ON events(task_id, id);
CREATE TABLE IF NOT EXISTS url_cache (
    url TEXT PRIMARY KEY,
    sha256 TEXT NOT NULL,
    fetched_at REAL NOT NULL,
    meta_json TEXT NOT NULL DEFAULT '{}'
);
"""


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


class MemoryStore:
    def __init__(self, settings: Settings):
        self.settings = settings
        self._conn: sqlite3.Connection | None = None
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ kurulum
    async def init(self) -> None:
        self.settings.ensure_dirs()
        await asyncio.to_thread(self._init_sync)

    def _init_sync(self) -> None:
        conn = sqlite3.connect(self.settings.db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.executescript(_SCHEMA)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.commit()
        self._conn = conn

    def _db(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("MemoryStore.init() çağrılmadı")
        return self._conn

    async def aclose(self) -> None:
        def _close() -> None:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

        await asyncio.to_thread(_close)

    # ------------------------------------------------------------------ görev
    async def save_task(self, state: TaskState) -> None:
        payload = state.model_dump_json(exclude={"budget_guard"})

        def _save() -> None:
            with self._lock:
                db = self._db()
                db.execute(
                    "INSERT INTO tasks(id, prompt, status, state_json, created_at, updated_at) "
                    "VALUES(?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
                    "status=excluded.status, state_json=excluded.state_json, updated_at=excluded.updated_at",
                    (
                        state.id,
                        state.prompt,
                        state.status.value,
                        payload,
                        state.created_at.isoformat(),
                        state.updated_at.isoformat(),
                    ),
                )
                db.commit()

        await asyncio.to_thread(_save)

    async def load_task(self, task_id: str) -> dict[str, Any] | None:
        def _load() -> dict[str, Any] | None:
            with self._lock:
                row = self._db().execute("SELECT state_json FROM tasks WHERE id=?", (task_id,)).fetchone()
            return json.loads(row["state_json"]) if row else None

        return await asyncio.to_thread(_load)

    async def log_event(self, task_id: str, kind: str, payload: dict[str, Any]) -> None:
        def _log() -> None:
            with self._lock:
                db = self._db()
                db.execute(
                    "INSERT INTO events(task_id, kind, payload_json, created_at) VALUES(?,?,?,?)",
                    (task_id, kind, json.dumps(payload, ensure_ascii=False)[:20_000], _utc_now()),
                )
                db.commit()

        await asyncio.to_thread(_log)

    async def fail_stale_tasks(self, statuses: list[str], error: str) -> int:
        """Verilen durumlardaki görevleri ``FAILED`` yapar; etkilenen satır sayısını döner.

        Açılışta yarıda kalmış (``queued``/``planning``/``running``) kayıtları
        temizlemek için kullanılır. Hem ``status`` sütunu hem de ``state_json``
        içindeki durum/hata güncellenir; böylece ``load_task`` da tutarlı döner.
        """
        if not statuses:
            return 0
        normalized = [s.value if isinstance(s, TaskStatus) else str(s) for s in statuses]
        now = _utc_now()
        failed = TaskStatus.FAILED.value

        def _fail() -> int:
            with self._lock:
                db = self._db()
                placeholders = ", ".join("?" for _ in normalized)
                rows = db.execute(
                    f"SELECT id, state_json FROM tasks WHERE status IN ({placeholders})",
                    tuple(normalized),
                ).fetchall()
                if not rows:
                    return 0
                updates: list[tuple[str, str, str, str]] = []
                for row in rows:
                    try:
                        payload = json.loads(row["state_json"])
                    except (TypeError, ValueError):
                        payload = None
                    if isinstance(payload, dict):
                        payload["status"] = failed
                        payload["error"] = error
                        payload["updated_at"] = now
                        state_json = json.dumps(payload, ensure_ascii=False)
                    else:  # bozuk kayıt: yalnız durum sütununu güncelle
                        state_json = row["state_json"]
                    updates.append((failed, state_json, now, row["id"]))
                cursor = db.executemany(
                    "UPDATE tasks SET status=?, state_json=?, updated_at=? WHERE id=?",
                    updates,
                )
                db.commit()
                rowcount = cursor.rowcount
                return int(rowcount) if rowcount is not None and rowcount >= 0 else len(updates)

        return await asyncio.to_thread(_fail)

    async def events(self, task_id: str, limit: int = 500) -> list[dict[str, Any]]:
        def _events() -> list[dict[str, Any]]:
            with self._lock:
                rows = self._db().execute(
                    "SELECT kind, payload_json, created_at FROM events WHERE task_id=? ORDER BY id LIMIT ?",
                    (task_id, limit),
                ).fetchall()
            return [
                {"kind": r["kind"], "payload": json.loads(r["payload_json"]), "at": r["created_at"]}
                for r in rows
            ]

        return await asyncio.to_thread(_events)

    # ------------------------------------------------------------------ artefakt
    async def put_artifact(
        self,
        *,
        name: str,
        data: bytes | str,
        mime: str,
        task_id: str | None = None,
        meta: dict[str, Any] | None = None,
    ) -> Artifact:
        raw = data.encode("utf-8") if isinstance(data, str) else data
        digest = hashlib.sha256(raw).hexdigest()
        art_id = f"art_{digest[:16]}"
        ext = {"text/markdown": ".md", "text/html": ".html", "application/json": ".json"}.get(mime, ".txt")
        self.settings.ensure_dirs()
        path = self.settings.artifact_dir / f"{art_id}{ext}"

        def _write() -> None:
            if not path.exists():
                path.write_bytes(raw)
            with self._lock:
                db = self._db()
                db.execute(
                    "INSERT OR REPLACE INTO artifacts(id, task_id, name, mime, bytes, path, sha256, "
                    "created_at, meta_json) VALUES(?,?,?,?,?,?,?,?,?)",
                    (
                        art_id,
                        task_id,
                        name[:300],
                        mime,
                        len(raw),
                        str(path),
                        digest,
                        _utc_now(),
                        json.dumps(meta or {}, ensure_ascii=False)[:4000],
                    ),
                )
                db.commit()

        await asyncio.to_thread(_write)
        return Artifact(
            id=art_id,
            name=name[:300],
            mime=mime,
            bytes=len(raw),
            meta={**(meta or {}), "sha256": digest, "path": str(path)},
        )

    async def get_artifact_text(self, artifact_id: str, max_chars: int = 24_000) -> str:
        def _read() -> str:
            with self._lock:
                row = self._db().execute("SELECT path FROM artifacts WHERE id=?", (artifact_id,)).fetchone()
            if not row:
                return ""
            path = Path(row["path"])
            if not path.exists():
                return ""
            return path.read_text(encoding="utf-8", errors="replace")[:max_chars]

        return await asyncio.to_thread(_read)

    async def list_artifacts(self, task_id: str) -> list[dict[str, Any]]:
        def _list() -> list[dict[str, Any]]:
            with self._lock:
                rows = self._db().execute(
                    "SELECT id, name, mime, bytes, created_at, meta_json FROM artifacts WHERE task_id=? "
                    "ORDER BY created_at",
                    (task_id,),
                ).fetchall()
            return [
                {
                    "id": r["id"],
                    "name": r["name"],
                    "mime": r["mime"],
                    "bytes": r["bytes"],
                    "created_at": r["created_at"],
                    "meta": json.loads(r["meta_json"]),
                }
                for r in rows
            ]

        return await asyncio.to_thread(_list)

    # ------------------------------------------------------------------ önbellek
    async def url_seen(self, url: str, ttl_s: float = 6 * 3600) -> bool:
        def _seen() -> bool:
            with self._lock:
                row = self._db().execute("SELECT fetched_at FROM url_cache WHERE url=?", (url,)).fetchone()
            return bool(row) and (time.time() - row["fetched_at"]) < ttl_s

        return await asyncio.to_thread(_seen)

    async def mark_url(self, url: str, sha256: str, meta: dict[str, Any] | None = None) -> None:
        def _mark() -> None:
            with self._lock:
                db = self._db()
                db.execute(
                    "INSERT OR REPLACE INTO url_cache(url, sha256, fetched_at, meta_json) VALUES(?,?,?,?)",
                    (url, sha256, time.time(), json.dumps(meta or {}, ensure_ascii=False)[:4000]),
                )
                db.commit()

        await asyncio.to_thread(_mark)
