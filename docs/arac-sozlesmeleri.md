# Araç Sözleşmeleri

Bu doküman, modelin gördüğü **araç şemalarını**, araçların döndürdüğü **zarfı** ve arka plandaki
**servis API'lerini** tanımlar. Sözleşme değişikliği = geriye dönük uyumsuzluk; bu yüzden sürüm
numarası taşır (`x-otonom-tool-version`).

## 1. Ortak zarf

Her araç çağrısı `ToolResult` döner:

```json
{
  "ok": true,
  "summary": "planlayıcıya giden kısa metin (≤ 4000 karakter)",
  "data": { "küçük": "yapılandırılmış alanlar" },
  "artifact_id": "art_9f3a1c22b7d4e001",
  "error": null,
  "error_code": null,
  "bytes": 14208,
  "elapsed_ms": 1840
}
```

| Alan | Kural |
|---|---|
| `ok` | Araç işini yapabildi mi (HTTP 200 almak yeterli değil) |
| `summary` | **Tek** insan/model okunur özet; ham içerik asla |
| `data` | ≤ 8 KB, JSON serileştirilebilir |
| `artifact_id` | Ham çıktı `data/artifacts/` altında, SHA-256 ile |
| `error` | `ok=false` iken makine okunur mesaj |
| `error_code` | Makine okunur hata sınıfı; başarıda `null` (sözlük: §6) |
| `bytes` | Bütçeye işlenecek indirme miktarı |

Hata durumunda bile `summary` **anlamlı** olur: `"HATA: SearXNG HTTP 403 — JSON API kapalı"`.
Model hatayı görür, yeniden dener veya yaklaşımı değiştirir.

## 2. `search` — SearXNG

### 2.1 Şema

| Alan | Tip | Zorunlu | Varsayılan | Açıklama |
|---|---|---|---|---|
| `query` | string | ✅ | — | Arama sorgusu (doğal dil serbest) |
| `categories` | string | — | `general` | `general, news, science, it, images` |
| `time_range` | enum | — | — | `day, week, month, year` |
| `max_results` | int 1-15 | — | 8 | Dönen sonuç üst sınırı |
| `language` | string | — | `tr` | ISO dil kodu |
| `pageno` | int | — | 1 | Sayfa |
| `engines` | string | — | — | Virgüllü motor listesi (`google,bing`); SearXNG 400 dönerse parametre atılıp istek yinelenir |

### 2.2 Dönen `data`

```json
{
  "query": "2026 asgari ücret",
  "results": [
    {
      "title": "Asgari ücret 2026",
      "url": "https://ornek.com/haber",
      "snippet": "Komisyon kararına göre…",
      "engine": "google",
      "published": "2026-11-28T00:00:00",
      "score": 3.2
    }
  ],
  "answers": [],
  "suggestions": ["2026 asgari ücret zammı"],
  "unresponsive": [["brave", "timeout"]]
}
```

Normalleştirme: `utm_*`, `gclid`, `fbclid`, `ref_*` parametreleri ve fragment atılır; URL'ler
tekilleştirilir. Hata kodları: `403` → `search_json_disabled`, `429` → `search_rate_limited`.

Dayanıklılık: 429 ve 5xx yanıtlarında 0,8 sn ve 2 sn beklenerek en fazla iki kez yinelenir;
zaman aşımı yinelenmez (`search_timeout`). Sonuç boşsa dil parametresi kaldırılıp bir kez daha
denenir ve `data.language_fallback: true` eklenir.

### 2.3 Arka plan

`GET {OTONOM_SEARXNG_URL}/search?q=…&format=json&language=tr&safesearch=1&categories=general`

## 3. `read` — Crawl4AI

### 3.1 Şema

| Alan | Tip | Zorunlu | Açıklama |
|---|---|---|---|
| `url` | string | ✅ | http(s) URL; `DomainPolicy`'den geçer |
| `css_selector` | string | — | Yalnız bu bölgeyi çıkar |
| `wait_for_selector` | string | — | Bu seçici görünene kadar bekle |
| `js_code` | string | — | Yükleme sonrası JS (kaydırma, tıklama) |
| `max_chars` | int | — | Dönen metin sınırı (varsayılan 24k) |
| `timeout_ms` | int | — | İstek zaman aşımı (ms); `OTONOM_CRAWL4AI_TIMEOUT_S` üst sınırına kırpılır |
| `include_links` | bool | — | Sayfa bağlantıları da dönsün (varsayılan `true`) |

### 3.2 Dönen `data`

```json
{
  "url": "https://ornek.com/haber",
  "title": "Asgari ücret 2026",
  "status": 200,
  "chars": 14208,
  "links": [{"text": "", "href": "https://ornek.com/ilgili"}],
  "include_links": true,
  "injection_flags": []
}
```

`summary` biçimi:

```
OKUNDU: Asgari ücret 2026
HTTP 200 · 14208 karakter · 12 bağlantı
YÖNLENDİRİLDİ: https://...   ← yalnız yönlendirme varsa
Özet: <ilk ~700 karakter, temizlenmiş>
```

Enjeksiyon işareti varsa başa `[!] enjeksiyon işareti: talimat_ezme` eklenir.

- `redirected_url`, istenen URL'den farklı bir adrese yönlendirildiyse `data`ya eklenir.
- Metin **200 karakterden kısaysa** sayfa okunamamış sayılır: `ok=false`, `error_code="crawl_empty"`;
  özet `browse` aracını önerir.
- 502/503/504 yanıtları 1,5 sn beklenerek **bir kez** yinelenir.

### 3.3 Arka plan (servis kipi)

```http
POST {CRAWL4AI_URL}/crawl
Authorization: Bearer {CRAWL4AI_API_TOKEN}
Content-Type: application/json

{
  "urls": ["https://ornek.com/haber"],
  "browser_config": {"type": "BrowserConfig", "params": {"headless": true}},
  "crawler_config": {
    "type": "CrawlerRunConfig",
    "params": {
      "cache_mode": "BYPASS",
      "word_count_threshold": 40,
      "excluded_tags": ["script", "style", "nav", "footer", "noscript"],
      "markdown_generator": {
        "type": "DefaultMarkdownGenerator",
        "params": {"content_filter": {"type": "PruningContentFilter", "params": {"threshold": 0.45}}}
      }
    }
  }
}
```

Yanıt: `{"success": true, "results": [{"markdown": {"fit_markdown": "…"}, "metadata": {…}, "status_code": 200}]}`.
`/crawl` 404 dönerse araç otomatik olarak `POST /md` (`{"url": "...", "f": "fit"}`) ucuna düşer.

## 4. `browse` — Camoufox

### 4.1 Şema

| Alan | Tip | Zorunlu | Açıklama |
|---|---|---|---|
| `url` | string | ✅ | Açılacak URL |
| `actions` | array | — | Sıralı eylem listesi |
| `wait_for_selector` | string | — | Beklenecek seçici |
| `wait_until` | enum | — | `load, domcontentloaded, networkidle` |
| `screenshot` | bool | — | PNG artefakt üret |
| `max_chars` | int | — | Metin sınırı |

### 4.2 Eylem DSL'i

| `type` | Gerekli alanlar | Etki |
|---|---|---|
| `click` | `selector` | Öğeye tıkla |
| `fill` | `selector`, `value` | Girdi alanını doldur |
| `press` | `selector`, `value` | Tuş bas (`Enter`, `Escape`) |
| `wait` | `timeout_ms` | Bekle |
| `scroll` | — | 2500 px aşağı kaydır + bekle |
| `select` | `selector`, `value` | `<select>` seçeneği |
| `eval` | `value` | Sayfada JS çalıştır (sonuç `meta.eval_results`) |

### 4.3 Servis API'si

```http
POST {OTONOM_BROWSE_URL}/browse

{
  "url": "https://ornek.com/arama",
  "actions": [{"type": "fill", "selector": "#q", "value": "asgari ücret"},
              {"type": "press", "selector": "#q", "value": "Enter"}],
  "wait_until": "networkidle",
  "wait_for_selector": ".results",
  "timeout_ms": 30000,
  "screenshot": false,
  "include_html": false,
  "include_markdown": true,
  "locale": "tr-TR",
  "humanize": true,
  "block_resources": ["image", "media", "font"]
}
```

Yanıt:

```json
{
  "ok": true, "url": "https://ornek.com/arama?q=...", "status": 200,
  "title": "Arama sonuçları", "markdown": "…", "html": null,
  "links": [{"text": "Sonuç 1", "href": "https://…"}],
  "screenshot_b64": null, "error": null,
  "meta": {"elapsed_ms": 8421, "engine": "camoufox", "blocked_requests": 37, "actions_done": 2}
}
```

`GET /health` → `{"ok": true, "engine": "camoufox", "version": "…"}`.

### 4.4 İnsan devri sinyali (CAPTCHA)

Başlık veya metinde bot koruması kalıbı (CAPTCHA, `verify you are human`, "robot değilsiniz",
`cf-challenge` gibi) yakalanırsa istek **hata değil devir sinyali** olarak döner:

```json
{
  "ok": false,
  "error_code": "human_required",
  "summary": "İnsan devri gerekli: verify you are human",
  "data": {
    "url": "https://ornek.com/arama",
    "title": "Just a moment...",
    "status": 403,
    "signal": "verify you are human",
    "human_required": true,
    "chars": 812
  },
  "error": "sayfa bot koruması gösteriyor; otomatik tekrar denemek sonuç vermez. İnsan devri gerekli."
}
```

- Yeniden deneme yoktur; planlayıcıya insan devri bulgusu döner.
- Tarayıcı servisi 5xx dönerse 1,5 sn beklenip **bir kez** yinelenir; zaman aşımında tekrar yoktur
  (`error_code="browse_timeout"`).
- `screenshot: true` ise ekran görüntüsü `data.screenshot_artifact_id` alanında döner.

## 5. `extract` — yapılandırılmış çıkarım (LLM)

### 5.1 Şema

| Alan | Tip | Zorunlu | Açıklama |
|---|---|---|---|
| `source` | string | — | Tek kaynak (`art_…` kimliği veya http(s) URL); `sources` verilirse yok sayılır |
| `sources` | array | — | En fazla 5 kaynak; verilirse `source` yerine geçer |
| `question` | string | — | Serbest soru |
| `fields` | array | — | `[{name, description}]`, en fazla 12 |
| `max_chars` | int | — | Okunacak metin sınırı (30k) |

`source` veya `sources` ikilisinden **en az biri** zorunludur; ikisi de verilirse `sources` kazanır.
Sıra korunur, aynı kaynak iki kez sayılmaz. `fields` boşsa şema `{answer: string, quotes: string[]}`
olur.

### 5.2 Dönen `data`

```json
{
  "source": "artifact:art_9f3a1c22",
  "sources": ["artifact:art_9f3a1c22", "https://ornek.com/diger"],
  "artifact_id": "art_9f3a1c22",
  "artifact_ids": ["art_9f3a1c22", "art_bb21c9d0e4f1"],
  "extracted": {
    "zam_orani": "%27 (çelişki: %25)",
    "net_ucret": "22.104 TL"
  },
  "conflicts": {"zam_orani": ["%25"]},
  "injection_flags": []
}
```

- Her kaynak **ayrı** okunur ve ayrı çıkarım çağrısı yapılır; alanlar kaynak sırasıyla birleştirilir.
- İlk dolu değer kazanır; sonraki kaynak farklı bir dolu değer verdiyse değer
  `"<değer> (çelişki: <diğer>)"` biçiminde işaretlenir ve `conflicts` sözlüğüne yazılır.
- Okunamayan kaynaklar `data.source_errors` altında raporlanır; en az bir kaynak okunduysa `ok=true`.

Kurallar: yalnız metinde olan bilgi; olmayan alan `"bulunamadı"`; çıktı şemaya zorlanır
(`response_format=json_schema`, `temperature=0`).

## 6. Hata sözlüğü

Her başarısız `ToolResult`, `error_code` alanında aşağıdaki makine okunur sınıflardan birini taşır;
`summary` insan/model okunur mesajı verir. `ok=true` iken `error_code` `null`'dır.

| `error_code` | Anlam | Modelin yapması gereken |
|---|---|---|
| `policy_denied` | SSRF, robots.txt veya alan adı reddi | Başka kaynak dene; kısıtı zorlama |
| `tool_error` | Aracın sınıflandırılmamış hatası (ör. servis kapalı) | Farklı araç veya yaklaşım dene |
| `network_error` | DNS/TCP/TLS/timeout (`httpx`) | 1 kez tekrar, sonra alternatif |
| `unknown_tool` | Kayıtlı olmayan araç adı | `/tools` listesinden geçerli bir araç seç |
| `internal_error` | Beklenmeyen istisna | Farklı araç dene |
| `search_json_disabled` | SearXNG 403: JSON API kapalı | Yöneticiye bildir; `read` ile devam et |
| `search_rate_limited` | SearXNG 429: tekrarlar tükendi | Bekle veya farklı kaynak |
| `search_timeout` | SearXNG zaman aşımı (tekrar yok) | Farklı sorgu veya kaynak dene |
| `crawl_empty` | Sayfadan 200 karakterden az metin çıktı | `browse` aracına geç |
| `human_required` | CAPTCHA/insan doğrulama sayfası | İnsan devri bulgusu üret; tekrar deneme |
| `browse_timeout` | Tarayıcı zaman aşımı (tekrar yok) | Daha küçük sayfa dene veya `read`e dön |

## 7. Politika uygulama noktaları

1. `ToolRegistry.run` → bilinmeyen araç reddi.
2. `ToolContext.guard_url` → `validate_url` + `assert_public_host` + `RateLimiter.acquire`.
3. `DomainPolicy.check` → robots.txt (TTL 1 saat önbellek).
4. `BudgetGuard` → adım/çağrı/bayt (döngü tarafında).

Hiçbir araç kendi başına URL doğrulaması **yapmaz**; hepsi `guard_url` kullanır.

## 8. MCP ile genişletme (v2)

Araçlar bugün süreç içi `Tool` protokolüdür. Aynı şemalar MCP sunucusu olarak da yayınlanabilir
(`mcp` Python SDK, `@mcp.tool()` dekoratörü, stdio veya Streamable HTTP taşıma). O zaman orkestratör
`ToolRegistry`'yi MCP istemcisiyle doldurur; sözleşme (şema + zarf) değişmez. Üçüncü taraf araçlar
bu yolla eklenirken **politika sarmalayıcısı zorunludur** (MCP sunucusu `guard_url`'yi atlayamaz).
