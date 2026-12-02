# OTONOM — Yerel LLM ile İnternet Görevlerini Yürüten Ajan

[![CI](https://github.com/OWNER/otonom-agent/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/OWNER/otonom-agent/actions/workflows/ci.yml)

<sub>Depo sahibi/adı netleşince `SalihBademli` yerine gerçek slug yazılmalı.</sub>

Kullanıcıdan doğal dilde görev alır; **yerel** bir dil modeliyle planlar, **SearXNG** ile arar,
**Crawl4AI** ile okur, **Camoufox** ile etkileşime girer ve kaynak gösteren bir yanıt üretir.
Hiçbir veri üçüncü taraf model API'sine gitmez.

```
Kullanıcı ──► API/CLI ──► AgentLoop ──► Yerel model (vLLM/Ollama)
                              │
                              ├── search  → SearXNG   :8080
                              ├── read    → Crawl4AI  :11235
                              ├── browse  → Camoufox  :8088
                              └── extract → yerel model (şemalı)
```

| | |
|---|---|
| **Tasarım dokümanı** | [docs/mimari.md](docs/mimari.md) |
| **Araç sözleşmeleri** | [docs/arac-sozlesmeleri.md](docs/arac-sozlesmeleri.md) |
| **İşletme kılavuzu** | [docs/isletme.md](docs/isletme.md) |
| **Mimari kararlar (ADR)** | [docs/kararlar.md](docs/kararlar.md) |
| **Durum raporu (Faz 0)** | [docs/durum.md](docs/durum.md) |
| **API örnekleri (.http)** | [docs/api-ornekleri.http](docs/api-ornekleri.http) |
| **Diyagram** | [diagrams/mimari.png](diagrams/mimari.png) |

## Neden bu mimari?

1. **Karar ve yetki ayrı** — model hangi aracı çağıracağını söyler, ağa çıkan kod ayrıdır;
   model hiçbir zaman ham HTTP yetkisine sahip değildir.
2. **Ham metin planlayıcıya girmez** — sayfa içeriği artefakt olarak saklanır, modele kısa özet ve
   şema doğrulamalı alanlar döner (prompt injection'a karşı ~80× daha küçük saldırı yüzeyi).
3. **Ucuzdan pahalıya** — `search` → `read` → `extract` → `browse`; `browse` yalnız gerektiğinde.
4. **Bütçe birinci sınıf** — adım, araç çağrısı, token, süre ve bayt sınırlı; aşımda kısmi rapor.
5. **Kanıt zinciri** — her iddia URL + SHA-256'lı artefakt ile izlenebilir.

## Hızlı başlangıç

```bash
cp .env.example .env          # SEARXNG_SECRET ve CRAWL4AI_API_TOKEN değiştirin

# Modeli host'ta başlatın (GPU varsa; yoksa Ollama profili — docs/isletme.md §2)
vllm serve Qwen/Qwen3-32B-AWQ --quantization awq --max-model-len 32768 \
  --served-model-name qwen3-32b-instruct \
  --enable-auto-tool-choice --tool-call-parser hermes

docker compose up -d --build
curl -s http://127.0.0.1:8077/health | python -m json.tool
```

İlk görev:

```bash
curl -s -X POST http://127.0.0.1:8077/tasks -H "Content-Type: application/json" \
  -d '{"prompt":"Crawl4AI 0.9 sürümündeki yenilikleri üç kaynaktan özetle","wait":true}'
```

veya:

```bash
docker compose exec orchestrator otonom run "..." --stream
```

## Model olmadan deneme

Görev döngüsünü, araç sözleşmelerini ve değerlendirme paketini **model ve internet olmadan**
deneyebilirsiniz. `otonom demo`, gömülü fixture'larla plan → karar → gözlem → nihai yanıt akışını
satır satır yazdırır; `otonom eval`, `evals/golden/` altındaki altın küme görevlerini çevrimdışı
çalıştırıp geçen/kalan özetini verir (hepsi geçerse çıkış kodu 0, değilse 1).

```bash
cd orchestrator
pip install -e ".[dev]"

otonom demo                     # model/LLM ve ağ çağrısı yok
otonom eval                     # varsayılan paket: evals/golden
otonom eval --suite ../evals/golden --json   # makine okunur çıktı
```

PowerShell'de komutlar aynıdır; yalnızca sanal ortam etkinleştirme farklıdır
(`.venv\Scripts\Activate.ps1`). Demo ve eval, gerçek model yerine `ScriptedModel` ve gömülü
fixture araçları kullanır; `OTONOM_LLM_BASE_URL` erişilebilir olmasa da çalışır.

## Depo yapısı

```
otonom-agent/
├── docker-compose.yml           # searxng + crawl4ai + camoufox + orchestrator (+vllm/ollama profilleri)
├── .env.example
├── config/searxng/settings.yml  # JSON API açık, limiter kapalı
├── orchestrator/
│   ├── Dockerfile
│   ├── pyproject.toml
│   ├── otonom/
│   │   ├── loop.py              # durum makinesi, bütçe, fallback
│   │   ├── planner.py           # plan / karar / sentez
│   │   ├── llm.py               # OpenAI-uyumlu istemci, şema onarımı
│   │   ├── policy.py            # SSRF, robots, alan adı, hız
│   │   ├── safety.py            # enjeksiyon taraması, güvenilmeyen içerik
│   │   ├── memory.py            # SQLite + artefakt
│   │   ├── runtime.py           # kuyruk, eşzamanlılık, olay yayını
│   │   ├── api.py               # FastAPI + SSE
│   │   ├── cli.py
│   │   ├── eval/                # çevrimdışı değerlendirme (scripted model + fixture)
│   │   ├── prompts/             # planner, extractor, synthesizer
│   │   └── tools/               # search, read, browse, extract
│   └── tests/                   # politika, bütçe, arama, döngü
├── evals/
│   └── golden/                  # altın küme görevleri (JSON); model gerekmez
├── services/camoufox/           # tarayıcı mikroservisi (server.py + Dockerfile)
├── docs/
└── diagrams/
```

## Durum ve sınırlar (v1)

- ✅ Tek-ajan, dört araç, denetimli döngü, bütçe, SSE akışı, SQLite kayıt, Docker dağıtımı
- ⚠️ Kimlik doğrulamalı sitelerde oturum yönetimi yok (insan devri)
- ⚠️ Geri dönüşü olmayan işlemler (ödeme, gönderim) kapsam dışı
- ⚠️ PII redaksiyonu ve egress proxy Faz 1'de
- ⚠️ Testler `pytest` ile çalıştırılır: `cd orchestrator && pip install -e ".[dev]" && pytest -q`

## Lisans

Kod: kullanım amacına göre belirlenecek (varsayılan: kurum içi). Model ağırlıklarının lisansı
(Qwen3: Apache-2.0) ayrıca doğrulanmalıdır.
