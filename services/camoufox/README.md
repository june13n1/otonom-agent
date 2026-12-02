# Camoufox HTTP Servisi

Camoufox (stealth Firefox) tarayıcısını küçük bir FastAPI mikroservisi olarak sarar.
`POST /browse` bir URL açar, sıralı eylemleri uygular ve sayfa içeriğini Markdown,
HTML, bağlantılar ve ekran görüntüsüyle döndürür.

## Docker ile derleme ve çalıştırma

```bash
cd otonom-agent/services/camoufox
docker build -t camoufox-service .
docker run --rm -p 8088:8088 -e CAMOUFOX_MAX_CONCURRENCY=2 camoufox-service
```

Tarayıcı ikilisi derleme sırasında `python -m camoufox fetch` ile imaja indirilir;
çalışma anında internet gerekmez. İmaj, Camoufox'un dokümante ettiği kütüphane
adlarıyla uyum için Debian 12 (bookworm) tabanlı `python:3.12-slim-bookworm`
üzerine kurulur.

## Yerel çalıştırma

```bash
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python -m camoufox fetch
uvicorn server:app --host 0.0.0.0 --port 8088
```

## Ortam değişkenleri

| Değişken | Varsayılan | Açıklama |
|---|---|---|
| `PORT` | `8088` | Uvicorn dinleme portu. |
| `CAMOUFOX_HEADLESS` | `1` | `1` headless, `0` görünür pencere (yerelde X/Wayland gerekir). |
| `CAMOUFOX_MAX_CONCURRENCY` | `2` | Aynı anda çalışabilecek tarayıcı oturumu sayısı. |

## Uçlar

- `GET /health` → `{"ok": true, "engine": "camoufox", "version": "..."}`
- `POST /browse` → tarama sonucu

```bash
curl -s http://127.0.0.1:8088/health
```

```bash
curl -sS -X POST http://127.0.0.1:8088/browse \
  -H "Content-Type: application/json" \
  -d '{
    "url": "https://example.com",
    "wait_for_selector": "h1",
    "actions": [
      {"type": "scroll", "value": "bottom"},
      {"type": "eval", "value": "document.title"}
    ],
    "screenshot": false
  }'
```

Örnek yanıt (kısaltılmış):

```json
{
  "ok": true,
  "url": "https://example.com/",
  "status": 200,
  "title": "Example Domain",
  "markdown": "# Example Domain\n\nThis domain is for use in illustrative examples...",
  "html": null,
  "links": [{"text": "More information...", "href": "https://iana.org/domains/example"}],
  "screenshot_b64": null,
  "error": null,
  "meta": {
    "elapsed_ms": 1234,
    "engine": "camoufox",
    "blocked_requests": 3,
    "actions_done": 2,
    "warnings": [],
    "eval_results": ["Example Domain"]
  }
}
```

## Eylemler

| `type` | `selector` | `value` |
|---|---|---|
| `click` | zorunlu | — |
| `fill` | zorunlu | doldurulacak metin |
| `press` | opsiyonel | tuş adı (`Enter` vb.) |
| `wait` | opsiyonel | seçici varsa seçiciyi bekler; yoksa `timeout_ms` (veya `value`) kadar milisaniye |
| `scroll` | opsiyonel | `top`, `bottom` veya piksel (varsayılan 2500) |
| `goto` | — | gidilecek http/https URL |
| `select` | zorunlu | değer; `label=` / `index=` önekleri desteklenir |
| `eval` | — | çalıştırılacak JavaScript |

## Davranış notları

- `block_resources` varsayılanı `["image","media","font"]`; boş liste (`[]`) tüm kaynakları yükler.
- Proxy `http://kullanici:parola@host:port` biçiminde verilebilir; parola ayrıştırılıp
  Playwright proxy sözlüğüne ayrı alan olarak aktarılır.
- Çalışma zamanı hatalarında HTTP 200 ve `ok=false` döner; doğrulama hatası 422,
  beklenmeyen hata 500 olur ve her durumda aynı JSON şeması kullanılır.
- Bilinmeyen eylem türleri ve eylem hataları isteği düşürmez; `meta.warnings` içine yazılır.
- `wait_for_selector` eylemlerden **sonra** uygulanır (form gönderimi → sonuç tablosu senaryosu).
- Markdown 20.000, bağlantı listesi 200 öğe ile sınırlıdır; `include_html` varsayılan olarak kapalıdır.
- Tüm tarama `timeout_ms + 5 sn` ile sınırlandırılır ve eşzamanlılık semaforu ile korunur.
- Sürümler upstream'i takip eder; `requirements.txt` bilinçli olarak `>=` alt sınırları kullanır.
  Tam tekrarlanabilir imaj için sürümleri bir lock/constraints dosyasıyla sabitleyin.
