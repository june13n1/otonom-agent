# İşletme Kılavuzu (Runbook)

## 1. Ön koşullar

| Bileşen | Gerekli | Not |
|---|---|---|
| Docker + Compose v2 | ✅ | Windows: Docker Desktop (WSL2 arka ucu) |
| Python 3.11+ | Yalnız geliştirme/test için | Konteynerler kendi Python'unu getirir |
| GPU (≥12 GB) | Önerilir | Yoksa Ollama profiliyle CPU'da çalışır (yavaş) |
| Disk | ~15 GB | Model ağırlıkları + tarayıcı + artefaktlar |

## 2. Hızlı başlangıç

```bash
# 1) Yapılandırma
cp .env.example .env
#   .env içinde SEARXNG_SECRET ve CRAWL4AI_API_TOKEN değerlerini değiştirin.

# 2) Modeli başlatın (model HOST'ta çalışır — GPU passthrough gerekmez)
vllm serve Qwen/Qwen3-32B-AWQ --quantization awq --max-model-len 32768 \
  --served-model-name qwen3-32b-instruct \
  --enable-auto-tool-choice --tool-call-parser hermes

# 3) Araç servislerini ayağa kaldırın
docker compose up -d --build

# 4) Sağlık kontrolü
docker compose ps
curl -s http://127.0.0.1:8077/health | python -m json.tool

# 5) İlk görev
curl -s -X POST http://127.0.0.1:8077/tasks \
  -H "Content-Type: application/json" \
  -d '{"prompt":"2026 asgari ücret zammını üç bağımsız kaynaktan doğrula ve tablo hâlinde özetle.","wait":true}' \
  | python -m json.tool
```

GPU'suz hızlı deneme:

```bash
docker compose --profile cpu up -d ollama
docker compose exec ollama ollama pull qwen3:8b
# .env: OTONOM_LLM_BASE_URL=http://host.docker.internal:11434/v1
#       OTONOM_PLANNER_MODEL=qwen3:8b
#       OTONOM_EXTRACTOR_MODEL=qwen3:8b
docker compose up -d orchestrator
```

Modeli de Compose içinde çalıştırmak (Linux + NVIDIA Container Toolkit):

```bash
docker compose --profile gpu up -d vllm
# .env: OTONOM_LLM_BASE_URL=http://vllm:8000/v1
```

> Model kurmadan döngüyü denemek için §8.1'deki `otonom demo` ve `otonom eval` komutlarına bakın;
> ikisi de çevrimdışıdır, model ve İnternet gerektirmez.

## 3. CLI

```bash
# Konteyner içinde
docker compose exec orchestrator otonom health
docker compose exec orchestrator otonom tools
docker compose exec orchestrator otonom run "Crawl4AI'nin son sürümündeki yenilikleri özetle" --stream

# Yerel geliştirme
cd orchestrator && pip install -e ".[dev]"
otonom run "..." --json
otonom serve --host 127.0.0.1 --port 8077
```

## 4. API

| Uç | Yöntem | Açıklama |
|---|---|---|
| `/health` | GET | Model + araç + bütçe durumu |
| `/tools` | GET | Kayıtlı araçların JSON şemaları |
| `/tasks` | POST | Görev oluştur (`wait: true` senkron) |
| `/tasks/{id}` | GET | Durum, plan, gözlemler, kullanım |
| `/tasks/{id}/events` | GET | SSE canlı akış |
| `/tasks/{id}/cancel` | POST | İptal |
| `/tasks/{id}/approve` | POST | İnsan onayı — `waiting_human` görevini sürdürür (`202`; `409` askıda değil) |
| `/artifacts/{id}` | GET | Artefakt metni |
| `/metrics` | GET | Prometheus sayaçları (API anahtarı istemez; dışarıya kapalı tutun) |

`OTONOM_API_KEY` doluysa `/metrics` dışındaki tüm uçlar `X-API-Key` ister.

Canlı akış:

```bash
curl -N http://127.0.0.1:8077/tasks/<task_id>/events
# data: {"kind":"decision","tool":"search","thought":"...","task_id":"task_..."}
# data: {"kind":"observation","tool":"search","ok":true,"summary":"...","elapsed_ms":512}
```

## 5. Yapılandırma

| Ayar | Varsayılan | Değiştirme gerekçesi |
|---|---|---|
| `OTONOM_MAX_STEPS` | 24 | Karmaşık görevlerde artırın (token maliyeti artar) |
| `OTONOM_MAX_TOKENS` | 160000 | Uzun raporlarda artırın |
| `OTONOM_ALLOWED_DOMAINS` | `[]` | Üretimde alan adı listesi verin |
| `OTONOM_PER_DOMAIN_RPS` | 0.5 | Hedef site katıysa düşürün |
| `OTONOM_RESPECT_ROBOTS_TXT` | `true` | Kapatmayı yalnız sahibi olduğunuz sitelerde düşünün |
| `OTONOM_CRAWL4AI_MODE` | `service` | Servis yoksa `local` (paket kuruluysa) |
| `OTONOM_BROWSE_MODE` | `service` | Tarayıcı gerekmeyen kurulumlarda `off` |
| `OTONOM_TASK_CONCURRENCY` | 2 | GPU/CPU kapasitesine göre |
| `OTONOM_APPROVAL_TOOLS` | `[]` | `["browse","read"]` gibi; eşleşen araç çağrısı öncesi onay istenir |
| `OTONOM_APPROVAL_DOMAINS` | `[]` | `["banka.example.com"]`; bu alan adlarına gidiş onay ister |
| `OTONOM_LOG_FORMAT` | `text` | `json` → yapılandırılmış günlük (Loki/ELK için) |

Üretim için hazır bir profil var: `.env.production.example` (dar alan adı listesi, `browse` için insan onayı,
0,3 rps hız sınırı, JSON günlük, zorunlu API anahtarı). Kopyalayıp sırları doldurun:

```powershell
copy .env.production.example .env
```

`config/searxng/limiter.toml` yalnızca limiter açıldığında devreye girer; kapalıyken (varsayılan) uyarıyı susturur.

## 6. İşletim

### 6.1 Günlükler

```bash
docker compose logs -f orchestrator
docker compose logs -f camoufox | tail -50
```

Ajan günlükleri `task_…` kimliği taşır; olaylar ayrıca SQLite `events` tablosundadır.

### 6.2 Kayıtlar ve artefaktlar

```
data/
├── otonom.sqlite3        # tasks, artifacts, events, url_cache
└── artifacts/            # art_<hash>.md / .html / .json / .png
```

```bash
# Son görevler
sqlite3 data/otonom.sqlite3 "select id,status,substr(prompt,1,60),updated_at from tasks order by updated_at desc limit 10;"
# Bir görevin olayları
sqlite3 data/otonom.sqlite3 "select kind,created_at from events where task_id='task_…' order by id;"
```

### 6.3 Yedekleme ve saklama

```bash
# Yedek (WAL modunda güvenli kopya)
sqlite3 data/otonom.sqlite3 ".backup 'data/backup-$(date +%F).sqlite3'"
tar -czf artifacts-$(date +%F).tgz data/artifacts
```

Öneri: artefaktlar 30 gün, olaylar 30 gün, görev kayıtları 90 gün. Temizlik betiği Faz 1 kapsamındadır;
şimdilik cron ile `find data/artifacts -mtime +30 -delete` benzeri bir iş yeterlidir.

### 6.4 Model değişimi

1. Yeni modeli `--served-model-name` ile yayına alın.
2. `.env` içinde `OTONOM_PLANNER_MODEL` / `OTONOM_EXTRACTOR_MODEL` güncelleyin.
3. `docker compose up -d orchestrator` (yeniden başlatma yeterli, durum kaybolmaz).
4. Altın kümeyi yeniden koşun (§8).

## 7. Sorun giderme

| Belirti | Olası neden | Çözüm |
|---|---|---|
| `/health` → `llm.ok=false` | Model sunucusu erişilemez | `curl $OTONOM_LLM_BASE_URL/models`; konteynerden `host.docker.internal` çözülüyor mu? |
| `search` → `HTTP 403` | SearXNG JSON formatı kapalı | `config/searxng/settings.yml`: `search.formats: [html, json]`, sonra `docker compose restart searxng` |
| `search` → `HTTP 429` | Limiter açık | `server.limiter: false` veya `pass_ip` |
| `read` → `HTTP 401` | Crawl4AI token uyuşmuyor | `.env`'deki `OTONOM_CRAWL4AI_TOKEN` = `CRAWL4AI_API_TOKEN` |
| `read` boş metin | JS ile render edilen sayfa | `browse` aracına düşün; veya `wait_for_selector` verin |
| `browse` → 500/timeout | Tarayıcı kaynağı yetersiz | `CAMOUFOX_MAX_CONCURRENCY=1`, `shm_size: 1g`, mem_limit artırın |
| Planner hep aynı aracı seçiyor | Model/istem uyumsuzluğu | `prompts/planner.md` araç tablosunu gözden geçirin; `temperature` 0.1-0.2 |
| Görev `FAILED`, "plan üretilemedi" | Model yüklü değil / 400 | vLLM günlüğü; `--enable-auto-tool-choice` ve parser doğru mu? |
| JSON onarım turu sık | Guided decoding kapalı | vLLM'de `--guided-decoding-backend xgrammar`; Ollama'da `format: json` |
| Aşırı yavaş (adım başı > 20 s) | Model CPU'da / bağlam şişkin | GPU'ya geçin; `max-model-len` düşürün; gözlem özetlerini kısaltın |
| `politika reddi: özel/ağ içi adres` | SSRF koruması | Beklenen davranış; iç servisleri `allowed_domains`'e eklemeyin, araç servisleri ayrıdır |
| `otonom demo` çalışmıyor (`command not found`) | Paket kurulmamış veya yanlış sanal ortam; eski kurulumda `demo` alt komutu yok | `cd orchestrator && pip install -e ".[dev]"`; doğru `.venv` etkin mi? `python -m otonom.cli demo` ile aynı hatayı doğrulayın |
| `otonom eval` görevi kalıyor (KALDI) | Senaryo `expect` ölçütlerini karşılamıyor: `must_contain` metni yanıtta yok, `min_findings`/`artifacts_min` tutmuyor veya atıf eksik | `otonom eval --json` çıktısındaki `reasons` alanına bakın; `evals/golden/*.json` içindeki `scenario` ve `expect` alanlarını uyumlu hâle getirin |

## 8. Kalite ve regresyon

### 8.1 Model olmadan doğrulama (demo + eval)

`otonom demo` ve `otonom eval` gerçek model ve İnternet çağrısı yapmaz: `AgentLoop`, gömülü
fixture araçlarla ve `ScriptedModel` ile çalışır. Model kurmadan döngüyü, araç sözleşmelerini ve
altın kümeyi doğrulamak için ilk adım budur.

```bash
cd orchestrator
pip install -e ".[dev]"

otonom demo        # plan → karar → gözlem → nihai yanıt; başarıda çıkış kodu 0
otonom eval        # varsayılan paket: evals/golden; tümü geçerse 0, değilse 1
otonom eval --json # makine okunur JSON (CI/otomasyon)
otonom eval --suite ../evals/golden
```

`python -m otonom.eval` aynı `--suite` / `--json` seçenekleriyle çalışır. Demo ve eval, paket
kurulduktan sonra `otonom` komutuyla çalıştırılır; `--suite` için verilen göreli yol çalışma
dizinine göre çözülür, verilmezse `evals/golden` aranır.

PowerShell'de komutlar aynıdır; yalnızca sanal ortam etkinleştirme farklıdır
(`.venv\Scripts\Activate.ps1`).

### 8.2 CI / otomatik testler

[`.github/workflows/ci.yml`](../.github/workflows/ci.yml) her push ve pull request'te (proje
yolları değiştiğinde) şunları çalıştırır: Python 3.12 + pip önbelleği,
`pip install -e "./orchestrator[dev]"`, `python -m compileall -q orchestrator`,
`ruff check orchestrator`, `pytest -q orchestrator/tests` ve `docker compose config -q`.

Aynı kontrolleri yerelde koşmak için:

```bash
cd orchestrator
pip install -e ".[dev]"
python -m compileall -q otonom
ruff check otonom tests
pytest -q
cd ..
cp .env.example .env      # compose, SEARXNG_SECRET ve CRAWL4AI_API_TOKEN ister
docker compose config -q
```

Windows PowerShell'de `cp` yerine `Copy-Item .env.example .env` kullanın; diğer komutlar aynıdır.

### 8.3 Altın küme

`evals/golden/*.json` görev tanımlarını içerir; `otonom eval` bunları çevrimdışı koşar ve
geçen/kalan görevleri raporlar. Gerçek model ve İnternet ile uçtan uca değerlendirme, atıf
doğrulaması ve çelişki tespiti Faz 2 kapsamındadır.

## 9. Üretim kontrol listesi

- [ ] `OTONOM_API_KEY` tanımlı ve güçlü; API yalnız iç ağdan erişilebilir.
- [ ] `camoufox` ve `crawl4ai` portları dışarıya publish edilmiyor.
- [ ] `.env` sırları bir sır deposunda (Vault/Docker secrets), repoda değil.
- [ ] `OTONOM_ALLOWED_DOMAINS` görev alanına göre daraltıldı.
- [ ] Egress proxy + allowlist (Faz 1) devrede.
- [ ] Disk kota/uyarı izleme, artefakt TTL temizliği.
- [ ] Yedekleme denenmiş (restore testi yapılmış).
- [ ] Altın küme skoru sürümle birlikte kayıt altında.
- [ ] Loglarda kişisel veri taraması (PII) yapıldı.

## 10. Geliştirme akışı

```
orchestrator/otonom/
├── loop.py      döngü (durum makinesi)
├── planner.py   plan/karar/sentez istemleri
├── llm.py       OpenAI-uyumlu istemci + şema onarımı
├── policy.py    SSRF/robots/hız
├── safety.py    enjeksiyon taraması, temizleme
├── memory.py    SQLite + artefakt
├── runtime.py   kuyruk, eşzamanlılık, olaylar
├── api.py       FastAPI + SSE
└── tools/       search, read, browse, extract
```

Yeni araç eklemek: `tools/base.py`'deki `Tool` protokolünü uygulayın (`name`, `description`,
`parameters`, `run`), `tools/__init__.py` içindeki `build_registry`'ye ekleyin, testte
`ToolRegistry` üzerinden çağırın. URL kullanan her araç `ctx.guard_url()` çağırmak zorundadır.
