"""HTTP arayüzü: görev gönderme, canlı olay akışı (SSE), sağlık kontrolü."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, Field

from .config import Settings, get_settings
from .loop import current_task_id
from .runtime import AgentRuntime
from .state import TaskStatus

log = logging.getLogger("otonom.api")

_runtime: AgentRuntime | None = None


class JsonLogFormatter(logging.Formatter):
    """Kök günlükçü için tek satır JSON biçimlendirici.

    Alanlar: ``ts``, ``level``, ``logger``, ``msg`` ve varsa ``task_id``. Görev
    kimliği kayıtta yoksa etkin asyncio görevinin bağlam değişkeninden alınır.
    """

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        task_id = getattr(record, "task_id", None) or current_task_id()
        if task_id:
            payload["task_id"] = task_id
        if record.exc_info:
            payload["exc_info"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, default=str)


def configure_logging(settings: Settings) -> None:
    """``OTONOM_LOG_FORMAT=json`` ise kök günlükçüyü JSON satırlara geçirir.

    Değişken tanımlı değilse veya ``json`` dışında bir değer taşıyorsa mevcut
    insan-okur biçim (uvicorn/CLI tarafından kurulan) korunur.
    """
    if os.environ.get("OTONOM_LOG_FORMAT", "").strip().lower() != "json":
        return
    handler = logging.StreamHandler()
    handler.setFormatter(JsonLogFormatter())
    root = logging.getLogger()
    for existing in list(root.handlers):
        root.removeHandler(existing)
    root.addHandler(handler)
    root.setLevel(getattr(logging, settings.log_level.upper(), logging.INFO))


def runtime() -> AgentRuntime:
    global _runtime
    if _runtime is None:
        _runtime = AgentRuntime(get_settings())
    return _runtime


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    configure_logging(settings)
    rt = runtime()
    await rt.start()
    log.info("OTONOM API hazır · araçlar=%s", rt.registry.names())
    yield
    await rt.aclose()


app = FastAPI(
    title="OTONOM Ajan API",
    version="0.1.0",
    description="Yerel LLM orkestratörlü otonom ajan; SearXNG + Crawl4AI + Camoufox araçları.",
    lifespan=lifespan,
)


async def require_key(x_api_key: Annotated[str | None, Header()] = None) -> None:
    expected = get_settings().api_key
    if expected and x_api_key != expected:
        raise HTTPException(status_code=401, detail="geçersiz veya eksik X-API-Key")


class TaskRequest(BaseModel):
    prompt: str = Field(min_length=3, max_length=8000)
    wait: bool = Field(default=False, description="True ise yanıt görev bitene kadar bekler.")


class TaskResponse(BaseModel):
    task_id: str
    status: str
    answer: str | None = None
    error: str | None = None


class ApprovalRequest(BaseModel):
    approved: bool
    note: str | None = None


@app.get("/health", dependencies=[Depends(require_key)])
async def health() -> dict[str, Any]:
    return await runtime().health()


@app.get("/metrics")
async def metrics() -> Response:
    """Prometheus metin biçiminde sayaçlar.

    Kimlik doğrulaması **istenmez**: yalnızca toplam sayaçlar döner, görev
    içeriği veya URL sızdırmaz. Uç noktanın dağıtımda dışarıya kapalı
    tutulması önerilir.
    """
    return Response(
        content=runtime().metrics_text(),
        media_type="text/plain; charset=utf-8",
    )


@app.get("/tools", dependencies=[Depends(require_key)])
async def tools() -> dict[str, Any]:
    rt = runtime()
    return {"tools": rt.registry.specs()}


@app.post("/tasks", response_model=TaskResponse, dependencies=[Depends(require_key)])
async def create_task(req: TaskRequest) -> TaskResponse:
    rt = runtime()
    if req.wait:
        state = await rt.run_blocking(req.prompt)
        return TaskResponse(task_id=state.id, status=state.status.value, answer=state.answer, error=state.error)
    state = await rt.submit(req.prompt)
    return TaskResponse(task_id=state.id, status=state.status.value)


@app.get("/tasks/{task_id}", dependencies=[Depends(require_key)])
async def get_task(task_id: str) -> dict[str, Any]:
    state = runtime().get_state(task_id)
    if state is None:
        stored = await runtime().memory.load_task(task_id)
        if stored is None:
            raise HTTPException(status_code=404, detail="görev bulunamadı")
        meta = stored.get("meta") if isinstance(stored.get("meta"), dict) else {}
        stored["pending_action"] = meta.get("pending_action")
        return stored
    data = state.model_dump(mode="json", exclude={"budget_guard"})
    data["pending_action"] = state.meta.get("pending_action")
    data["usage"] = {
        "steps": state.budget_guard.usage.steps if state.budget_guard else None,
        "tool_calls": state.budget_guard.usage.tool_calls if state.budget_guard else None,
        "tokens": state.budget_guard.usage.total_tokens if state.budget_guard else None,
        "elapsed_s": round(state.budget_guard.usage.elapsed_s, 1) if state.budget_guard else None,
    }
    return data


@app.post("/tasks/{task_id}/approve", status_code=202, dependencies=[Depends(require_key)])
async def approve_task(task_id: str, req: ApprovalRequest) -> dict[str, Any]:
    """Askıdaki (``waiting_human``) görevi onay/ret ile sürdürür.

    Gövde: ``{"approved": true, "note": "..."}``. Yanıt ``202`` ile
    ``{"task_id", "status"}`` döner (onay sonrası görev ``queued``). Görev
    askıda değilse ``409``, hiç yoksa ``404``.
    """
    rt = runtime()
    state = rt.get_state(task_id)
    if state is None:
        stored = await rt.memory.load_task(task_id)
        if stored is None:
            raise HTTPException(status_code=404, detail="görev bulunamadı")
        if stored.get("status") != TaskStatus.WAITING_HUMAN.value:
            raise HTTPException(status_code=409, detail="görev insan onayı beklemiyor")
    elif state.status is not TaskStatus.WAITING_HUMAN:
        raise HTTPException(status_code=409, detail="görev insan onayı beklemiyor")

    resumed = await rt.resume(task_id, req.approved, req.note)
    if resumed is None:
        raise HTTPException(status_code=409, detail="görev insan onayı beklemiyor")
    return {"task_id": task_id, "status": resumed.status.value}


@app.post("/tasks/{task_id}/cancel", dependencies=[Depends(require_key)])
async def cancel_task(task_id: str) -> dict[str, Any]:
    return {"cancelled": runtime().cancel(task_id)}


@app.get("/tasks/{task_id}/events", dependencies=[Depends(require_key)])
async def task_events(task_id: str) -> StreamingResponse:
    rt = runtime()
    queue = rt.subscribe(task_id)

    async def stream():
        try:
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=15.0)
                except TimeoutError:
                    yield ": keep-alive\n\n"
                    continue
                yield f"data: {json.dumps(event, ensure_ascii=False, default=str)}\n\n"
                if event.get("kind") in ("end", "answer", "error") and event.get("status") in (
                    TaskStatus.DONE.value,
                    TaskStatus.FAILED.value,
                    TaskStatus.CANCELLED.value,
                    None,
                ):
                    if event.get("kind") != "answer":
                        break
        finally:
            rt.unsubscribe(task_id, queue)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/artifacts/{artifact_id}", dependencies=[Depends(require_key)])
async def get_artifact(artifact_id: str, max_chars: int = 20000) -> dict[str, Any]:
    text = await runtime().memory.get_artifact_text(artifact_id, max_chars=max_chars)
    if not text:
        raise HTTPException(status_code=404, detail="artefakt bulunamadı")
    return {"artifact_id": artifact_id, "text": text}
