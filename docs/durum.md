# Durum Raporu — Faz 0 (çalışır iskelet)

| | |
|---|---|
| **Sürüm** | 0.2 |
| **Tarih** | 2026-12-02 |
| **Kapsam** | İskeletten **çalışır** duruma geçiş: insan devri, dayanıklılık, araç sertleştirme, çevrimdışı değerlendirme, CI |
| **Sonuç** | `ruff` temiz · **62 test geçti** · `otonom demo` geçti · golden küme **5/5** · gerçek SearXNG ile arama doğrulandı |

## 1. Bu turda yapılan iş bölümü

| İş paketi | Sorumlu ajan | Ana çıktı |
|---|---|---|
| İnsan devri + dayanıklılık | `runtime` | `WAITING_HUMAN` onay kapısı, `POST /tasks/{id}/approve`, açılış temizliği, görev zaman aşımı, `/metrics`, JSON günlük |
| Araç sertleştirme | `araclar` | `search` tekrar/dil düşüşü, `read` tekrar/`crawl_empty`, `browse` CAPTCHA→`human_required`, `extract` çok kaynak + çelişki, `ToolResult.error_code` |
| Çevrimdışı değerlendirme | `eval` | `otonom/eval/` (ScriptedModel + FixtureTools + harness), `evals/golden/*.json`, `otonom demo`, `otonom eval` |
| Doküman + CI + hijyen | `docsci` | 6 ADR, `.github/workflows/ci.yml`, `.dockerignore` (kök + iki bağlam), API örnekleri, doküman güncellemeleri |

Denetim, entegrasyon ve doğrulama ana ajanda yapıldı (§3).

## 2. Eklenen yetenekler

- **Onay kapısı:** `OTONOM_APPROVAL_TOOLS` / `OTONOM_APPROVAL_DOMAINS` eşleşince araç çağrılmadan önce görev askıya alınır (`waiting_human`), SSE'de `human_required` olayı yayınlanır; onay/ret `POST /tasks/{id}/approve` ile gelir. Onayda eylem planlayıcı atlanarak yürütülür, rette red gözlem olarak geri döner. Bütçe korunur, süreç içi bekleme yoktur.
- **Dayanıklılık:** açılışta yarım kalmış görevler `FAILED` işaretlenir; döngü bütçesine ek olarak sert zaman aşımı uygulanır; `GET /metrics` Prometheus sayaçları verir; `OTONOM_LOG_FORMAT=json` ile yapılandırılmış günlük.
- **Araçlar:** 429/5xx tekrarları, dil düşüşü, `crawl_empty` ve `human_required` gibi makine okunur hata kodları, çok kaynaklı çıkarımda çelişki işaretleme.
- **Model/internet olmadan doğrulama:** `otonom demo` (gömülü fixture ile tam döngü) ve `otonom eval` (golden küme; geçmezse çıkış kodu 1).

## 3. Denetim bulguları ve yapılan düzeltmeler

| Bulgu | Etki | Düzeltme |
|---|---|---|
| `ruff` 45 ihlal (42×E501, UP041, UP042) | CI kırmızı | Satır sınırı 120'ye çekildi, uzun satırlar bölündü, `asyncio.TimeoutError`→`TimeoutError`, `TaskStatus`→`StrEnum` |
| `test_search_tool` sorguları 1 karakterdi ("x") ve araç bunu reddediyor | 2 test hiç geçmiyordu | Sorgular "deneme" yapıldı (araç davranışı doğru) |
| `Observation` `error_code`/`data` taşımıyordu | `human_required`, `crawl_empty` planlayıcıya ulaşmıyordu | `Observation` alanları eklendi, `loop` aktarıyor |
| Dokümanlar `/approve` ve `/metrics` için "geliştiriliyor" diyordu | Yanlış durum bilgisi | `mimari.md` §4.4–4.5, `isletme.md` API tablosu, `api-ornekleri.http` güncellendi |
| `.env.example` yeni ayarları içermiyordu | Onay/günlük ayarları keşfedilemiyordu | `OTONOM_APPROVAL_TOOLS`, `OTONOM_APPROVAL_DOMAINS`, `OTONOM_LOG_FORMAT` eklendi |
| `.dockerignore` yalnız kökteydi (Docker bağlam köküne bakar) | Derleme bağlamında etkisizdi | `orchestrator/.dockerignore` ve `services/camoufox/.dockerignore` eklendi |

## 4. Doğrulama kanıtları

| Kontrol | Komut | Sonuç |
|---|---|---|
| Lint | `ruff check otonom tests` | **All checks passed** |
| Birim/entegrasyon testleri | `pytest -q` | **62 passed** (politika, bütçe, güvenlik, araçlar, döngü, runtime/onay, eval) |
| Çevrimdışı demo | `otonom demo` | **GEÇTİ** — plan → 2 karar → yanıt, model/ağ yok |
| Golden küme | `otonom eval` | **5/5 geçti** (temel bilgi, alan çıkarma, çelişen kaynak, haber özeti, etkileşimli sayfa) |
| API entegrasyonu | rotalar + metrik + ayar ayrıştırma | 13 rota, `/metrics` ve `/approve` mevcut, JSON liste ayarları okunuyor |
| **Gerçek SearXNG** | `docker compose up -d searxng` + `SearchTool` | **GEÇTİ** — 5 sonuç, 16 KB, özet üretildi (gerçek internet) |

### 4.1 Gerçek servisle yakalanan iki yapılandırma hatası

SearXNG ilk açılışta günlüğe şunu yazdı ve iki motor kayıt olamadı:

```
wikipedia engine requires general.contact_url (SEARXNG_CONTACT_URL)
ahmia: can't register engine (loading engine failed)
```

- `general.contact_url` tanımlı değildi → eklendi (2026.x sürümünde wikipedia/wikidata/OSM için zorunlu).
- `use_default_settings: true` ile tek tek `engines: [{name: ahmia, disabled: true}]` vermek motor kaydını bozuyordu → blok kaldırıldı, yerine yorumla `use_default_settings.engines.remove` örneği bırakıldı.
- `limiter.toml` eksikti → `config/searxng/limiter.toml` eklendi (limiter kapalıyken yalnızca uyarıyı kaldırır, açıldığında `pass_ip` için hazır).

Bu iki hata yalnızca konteyneri gerçekten çalıştırınca görünür hâle geldi; birim testleri yakalayamazdı.

> Not: Bu Windows oturumunda `pip`/`pytest` sistem geçici dizinlerine yazamadığı için bağımlılıklar tekerlek (wheel) olarak indirilip `deps/` altına açıldı ve testler `--basetemp`/`tmp_path` yönlendirmesiyle koşturuldu. Normal bir makinede/CI'da `pip install -e ".[dev]" && pytest -q` yeterlidir.

## 5. Bilinen sınırlar / sonraki adım (Faz 1)

1. **Egress proxy + allowlist** — orkestratörün dış dünyaya çıkışı bugün doğrudan; politika SSRF'i engelliyor ama ağ seviyesinde tek kapı yok.
2. **PII redaksiyonu ve saklama TTL'i** — artefaktlar 30 gün varsayımıyla elle temizleniyor; otomatik iş yok.
3. **Oturum yönetimi** — giriş gerektiren sitelerde insan devri dışında destek yok.
4. **`/metrics` kimlik doğrulaması** — bilinçli olarak anahtarsız; dağıtımda iç ağa kapatılmalı.
5. **Resume sonrası bütçe** — onay beklerken geçen süre `max_seconds` bütçesine dahil; uzun beklemelerde sürdürme bütçe aşımına düşebilir.
6. **Çok-ajan** — tek-ajan tavanı golden kümede ölçülmeden eklenmemeli (bkz. ADR-001).
