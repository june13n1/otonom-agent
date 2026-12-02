"""Senaryo tabanlı sahte model.

``ScriptedModel``, ``LocalLLM`` yerine geçebilecek bir **çevrimdışı** model
istemcisidir: plan ve kararları bir JSON senaryosundan sırayla döndürür. Gerçek
model çağrısı, ağ erişimi veya API anahtarı gerektirmez.

Senaryo biçimi::

    {
      "plan": {...},                 # schema_name == "plan" için
      "decisions": [ {...}, ... ],   # schema_name == "decision" için sırayla
      "texts": ["...", ...],         # text() çağrıları için sırayla (isteğe bağlı)
      "responses": [ {...}, ... ],   # bilinmeyen json şemaları için sırayla
      "answer": "..."                # senaryo tükendiğinde kullanılacak yedek yanıt
    }

Çağrı sayısı ve kaba token tahmini ``usage`` sözlüğünde tutulur; ``_on_usage``
özniteliği ``LocalLLM`` ile aynı sözleşmeyi sağlar. Döngünün token bütçesini
beslemek için ``otonom.llm`` içindeki bağlam değişkeni de çağrılır.
"""

from __future__ import annotations

import copy
from typing import Any

# Döngü, token tüketimini llm modülündeki ContextVar üzerinden bağlar; sahte
# modelin de bu sayacı beslemesi bütçe denetiminin çalışmasını sağlar.
from .. import llm as _llm_module

_DEFAULT_PLAN: dict[str, Any] = {
    "objective": "Senaryodaki görevi tamamla",
    "assumptions": ["Çevrimdışı senaryo modeli kullanılıyor"],
    "steps": [{"id": "s1", "goal": "Görevi tamamla", "tool": None, "depends_on": []}],
    "success_criteria": ["Nihai yanıt üretildi"],
}

_EXHAUSTED_ANSWER = (
    "Senaryodaki tüm adımlar tamamlandı. Elimdeki kanıtlarla görev burada "
    "bitiriliyor; başka bir araç çağrısı yapılmadı."
)


class ScriptedModel:
    """Plan/karar/metin dizisini sırayla döndüren çevrimdışı model."""

    def __init__(self, scenario: dict[str, Any] | None = None, *, on_usage: Any = None):
        raw = dict(scenario or {})
        self.scenario = raw
        self._plan = copy.deepcopy(raw.get("plan") or _DEFAULT_PLAN)
        self._decisions: list[dict[str, Any]] = [copy.deepcopy(d) for d in (raw.get("decisions") or [])]
        self._texts: list[str] = [str(t) for t in (raw.get("texts") or [])]
        self._responses: list[dict[str, Any]] = [copy.deepcopy(r) for r in (raw.get("responses") or [])]
        self._fallback_answer = str(raw.get("answer") or _EXHAUSTED_ANSWER)

        self.calls: list[str] = []
        self.usage: dict[str, int] = {
            "calls": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
        }
        self._on_usage = on_usage

    # ------------------------------------------------------------------ public
    @property
    def call_count(self) -> int:
        """Yapılan toplam model çağrısı sayısı."""
        return len(self.calls)

    async def json(
        self,
        *,
        system: str = "",
        user: str = "",
        schema: dict[str, Any] | None = None,
        schema_name: str = "",
        model: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        repair_attempts: int = 0,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Şema adına göre senaryodan sıradaki JSON yanıtını döndürür."""
        del schema, model, temperature, max_tokens, repair_attempts, kwargs
        self.calls.append(schema_name or "json")

        if schema_name == "plan":
            payload: dict[str, Any] = copy.deepcopy(self._plan)
        elif schema_name == "decision":
            payload = self._next_decision()
        elif self._responses:
            payload = self._responses.pop(0)
        elif self._decisions:
            # Bilinmeyen şema ama karar kaldıysa onu tüket (ör. extraction).
            payload = self._next_decision()
        else:
            payload = self._exhausted()

        self._meter(system, user, payload)
        return payload

    async def text(self, *, system: str = "", user: str = "", **kwargs: Any) -> str:
        """Sıradaki serbest metni; tükendiyse makul bir yedek yanıtı döndürür."""
        del kwargs
        self.calls.append("text")
        if self._texts:
            result = self._texts.pop(0)
        else:
            result = self._fallback_answer
        self._meter(system, user, result)
        return result

    async def aclose(self) -> None:
        """``LocalLLM`` ile uyumluluk için; kapatılacak bağlantı yok."""

    # ----------------------------------------------------------------- yardımcı
    def _next_decision(self) -> dict[str, Any]:
        if self._decisions:
            return self._decisions.pop(0)
        return self._exhausted()

    def _exhausted(self) -> dict[str, Any]:
        """Senaryo tükendiğinde döngüyü temiz biçimde bitiren karar."""
        return {
            "thought": "Senaryo tükendi; elimdeki kanıtlarla yanıtı veriyorum.",
            "tool": "finish",
            "answer": self._fallback_answer,
        }

    def _meter(self, system: str, user: str, payload: Any) -> None:
        """Çağrıyı sayar, kaba token tahminini hesaplar ve sayaçları besler."""
        prompt_tokens = len(str(system) + str(user)) // 4
        completion_tokens = len(str(payload)) // 4
        self.usage["calls"] += 1
        self.usage["prompt_tokens"] += prompt_tokens
        self.usage["completion_tokens"] += completion_tokens
        self.usage["total_tokens"] = self.usage["prompt_tokens"] + self.usage["completion_tokens"]

        if callable(self._on_usage):
            self._on_usage(prompt_tokens, completion_tokens)

        # AgentLoop, gerçek LLM'de olduğu gibi bağlam değişkenine bir sayaç bağlar.
        context_var = getattr(_llm_module, "_usage_cb", None)
        if context_var is not None:
            callback = context_var.get()
            if callback is not None:
                callback(prompt_tokens, completion_tokens)
