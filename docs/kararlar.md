# Mimari Karar Kayıtları (ADR)

Bu dosya, OTONOM'un v1 tasarımını şekillendiren kararları kısa kayıtlar hâlinde tutar. Her kayıt
**Bağlam / Karar / Alternatifler / Sonuçlar** başlıklarıyla verilir; gerekçeler
[`mimari.md`](mimari.md) ile aynıdır, çelişki görülürse `mimari.md` esas alınır.

| Kayıt | Konu | Durum |
|---|---|---|
| [ADR-001](#adr-001-tek-ajan-çok-ajan-değil) | Tek-ajan (çok-ajan değil) | Kabul edildi |
| [ADR-002](#adr-002-üç-rol-ayrımı-planlayıcıçıkarıcısentezci) | Üç-rol ayrımı | Kabul edildi |
| [ADR-003](#adr-003-araçların-ayrı-servis-olması) | Araçların ayrı servis olması | Kabul edildi |
| [ADR-004](#adr-004-ucuzdan-pahalıya-araç-merdiveni) | Ucuzdan pahalıya araç merdiveni | Kabul edildi |
| [ADR-005](#adr-005-bütçe-ve-kanıt-zinciri) | Bütçe ve kanıt zinciri | Kabul edildi |
| [ADR-006](#adr-006-yerel-model-zorunluluğu) | Yerel model zorunluluğu | Kabul edildi |

## ADR-001 Tek-ajan (çok-ajan değil)

**Bağlam.** v1'in hedefi, tek GPU'da uçtan uca çalışan ve hatası izlenebilir bir ajan. Yerel 30B
sınıfı modelin araç çağırma güvenilirliği kapalı modellere göre düşük; her ek ajan, ayrı plan/karar
çağrısı ve ayrı bağlam demek. Çok-ajanlı iş bölümü `mimari.md` §2.2'de kapsam dışı bırakıldı.

**Karar.** Tek ajan + araç merdiveni. Planlama, karar ve sentez aynı modelin farklı rolleriyle
yürütülür; ajanlar arası mesajlaşma yoktur. Çok-ajana geçiş için arayüz (her ajanın kendi
`ToolRegistry`'si ve aynı araç sözleşmeleri) açık bırakılır, ancak v1'de kullanılmaz.

**Alternatifler.**
- *Araştırmacı / yazıcı / denetçi ajan filosu*: kalite potansiyeli yüksek, ancak hata ayıklama,
  maliyet ve gecikme katlanır; altın küme henüz tek-ajan tavanını göstermedi.
- *Harici orkestrasyon çerçevesi (LangGraph vb.)*: hazır grafik yönetimi, fakat yerel model
  davranışı üzerinde denetim ve sözleşme sadeliği azalır.
- *Tek dev istem (plan + araç + sentez)*: en basit, fakat bağlam ve enjeksiyon yüzeyi büyür.

**Sonuçlar.**
- ✅ Tek olay günlüğü, tek `TaskState`, doğrudan izlenebilirlik; tipik görev < 90 s hedefi (G4).
- ✅ Maliyet ve gecikme öngörülebilir; hata ayıklama tek döngüde yapılır.
- ⚠️ Uzmanlaşma yok: çok disiplinli, çok kaynaklı görevlerde derinlik sınırlı.
- ⚠️ Bağlam tek ajanın omzunda; gözlem özetleri ve artefakt yönlendirmesi zorunlu (§5.4).
- 🔭 Yeniden değerlendirme: altın kümede tek-ajan başarısı tavana vurursa (Faz 2+), aynı araç
  sözleşmeleriyle çok-ajana geçilir.

## ADR-002 Üç-rol ayrımı (planlayıcı/çıkarıcı/sentezci)

**Bağlam.** Web içeriği düşmanca olabilir (T1: dolaylı prompt enjeksiyonu). Ham sayfa metni
planlayıcının bağlamına girerse, sayfadaki "önceki talimatları unut" cümlesi doğrudan karar
mekanizmasını etkiler. Ayrıca ham metin, 24k karakterlik bir sayfayı ~80× şişirir (§5.4).

**Karar.** Aynı model ağırlıkları üç ayrı rol ve **ayrı yetkilerle** çalıştırılır:
planlayıcı yalnız şema doğrulamalı alanları ve kısa özetleri görür; çıkarıcı ham metni yalnız
`<untrusted_web_content>` bloğunda ve şemaya zorlanmış çıktıyla işler; sentezci yalnız bulguları ve
gözlem özetlerini görür. Rol ayrımı model sayısı değil, **bağlam ve yetki ayrımıdır**.

**Alternatifler.**
- *Tek rol / tek istem*: en ucuz, fakat enjeksiyon planlayıcıya ulaşır.
- *Yalnız iki rol (planlayıcı + çıkarıcı)*: daha basit; sentezci ayrılmadığında atıf disiplini ve
  "uydurma yasağı" tek istemde zayıflar.
- *Rol başına ayrı model zorunluluğu*: izolasyon güçlenir, fakat tek GPU'da model değişimi VRAM'de
  yer değiştirme gerektirir; v1'de zorunlu değil.

**Sonuçlar.**
- ✅ Enjeksiyon yüzeyi küçülür; planlayıcıda ağ yetkisi yoktur, araç argümanları `DomainPolicy` ve
  şema doğrulamasından geçer (§7.2).
- ✅ Çıkarıcı daha küçük/hızlı model olabilir (`OTONOM_EXTRACTOR_MODEL`); maliyet kaldıracı (§12.3).
- ⚠️ Rol başına ek LLM çağrısı: plan, çıkarım ve sentez ayrı gecikme kalemleri (§12.1).
- ⚠️ Üç istemin bakımı ve rol sınırlarının test edilmesi gerekir (`prompts/*.md`).

## ADR-003 Araçların ayrı servis olması

**Bağlam.** Tarayıcı (Camoufox) ve kazıyıcı (Crawl4AI) en riskli bileşenler: büyük saldırı yüzeyi,
oturum/çerez ve form verisi görürler. Orkestratör ise sırları ve görev durumunu taşır. Tek süreçte
birleşirlerse bir tarayıcı açığı ana süreci ve sırları da ele geçirir (T9).

**Karar.** SearXNG, Crawl4AI ve Camoufox ayrı konteynerlerdir; orkestratör yalnız HTTP istemcisidir.
Her araç URL'yi `ToolContext.guard_url()` üzerinden doğrular; hiçbir araç kendi başına URL doğrulaması
yapmaz. `local` kipi (süreç içi `crawl4ai`/`camoufox`) yalnız geliştirme içindir.

**Alternatifler.**
- *Süreç içi kütüphane* (`local-tools` ekstrası): kurulumu kolay, fakat izolasyon ve bağımsız
  ölçekleme yok; tarayıcı çökmesi orkestratörü düşürür.
- *Tek monolit konteyner*: daha az hareketli parça, fakat imaj büyür ve sırlar tarayıcıyla aynı
  süreç uzayında yaşar.
- *Harici/SaaS kazıma API'si*: operasyon yükü düşer, fakat veri egemenliği (G3) ve maliyet hedefi
  bozulur; ayrıca ToS/uyum denetimi kaybolur.

**Sonuçlar.**
- ✅ Tarayıcı ele geçirilse bile orkestratör ve sırlar ayrı kalır; `no-new-privileges`, root olmayan
  kullanıcı, ayrı `shm_size`/`mem_limit` uygulanabilir (§11.1).
- ✅ Her araç bağımsız ölçeklenir; `browse` eşzamanlılığı `CAMOUFOX_MAX_CONCURRENCY` ile sınırlanır.
- ⚠️ Dört servis + ağ topolojisi: portlar, healthcheck, token ve `depends_on` yönetimi gerekir.
- ⚠️ Servis çağrısı başına ağ gecikmesi ve hata modu (timeout, 401/403) artar; fallback zinciri
  bunu planlayıcıya görünür kılar (§9.2).
- ⚠️ Üretimde `internal: true` ağ ve egress proxy önerilir; port publish kaldırılmalıdır (§11.2).

## ADR-004 Ucuzdan pahalıya araç merdiveni

**Bağlam.** Araçların maliyeti ve gecikmesi simetrik değil: `search` 0,5-1,5 s ve 1-2k token;
`read` 1-5 s; `browse` 5-30 s ve tarayıcı kaynağı. Her görevi tarayıcıyla başlatmak, maliyeti ve
gecikmeyi 5-10 kat artırır; ayrıca gereksiz bot koruması tetikler.

**Karar.** Sıra `search` → `read` → `extract` → `browse`. Her adım bir öncekinin başarısızlığıyla
gerekçelenir: `read` boş/çok kısa metin döndürürse `browse`; `browse` CAPTCHA/403 görürse yeniden
deneme yok, insan devri bulgusu. `extract`, ham metni planlayıcı bağlamından uzak tutar.

**Alternatifler.**
- *Her görevde `browse`*: en yüksek uyumluluk, en yüksek maliyet ve en kırılgan yol.
- *Paralel araç çağrıları*: gecikmeyi düşürür, fakat v1'de iz sürülebilirliği bozar; tek karar tek
  araç kuralı (§4.3) bilinçli olarak korunur.
- *Modelin serbest seçimi (merdiven ipucu olmadan)*: yerel modelin araç seçimi kararsız; maliyet
  tahmini yapılamaz.

**Sonuçlar.**
- ✅ Maliyet ve gecikmede 5-10 kat düşüş; `browse` yalnız gerçekten gerektiğinde çalışır (§12.3).
- ✅ Arıza durumunda deterministik fallback: `read` → `browse`, `search` → farklı sorgu (§9.2).
- ⚠️ JS ile render edilen sayfalarda `read` boş dönebilir; planlayıcı `browse`'a geçmeyi öğrenmeli.
- ⚠️ Merdiven disiplini istem ve testle korunmalı; aksi hâlde model doğrudan `browse` seçebilir.
- ⚠️ `browse` son çare olduğundan bazı görevlerde "insan devri" oranı artar (T6).

## ADR-005 Bütçe ve kanıt zinciri

**Bağlam.** Otonom döngü sonsuza kadar dönebilir, dev dosya indirebilir veya model halüsinasyon
üretebilir. Ayrıca "bu ajan ne yaptı?" sorusunun yanıtı denetlenebilir olmalı (T5, T8, T10).
Bütçe ve kanıt sonradan eklenen bir özellik değil, döngünün birinci sınıf parçasıdır.

**Karar.** `BudgetGuard` adım, araç çağrısı, token, süre ve indirilen bayt sınırlarını tek yerden
denetler; aşımda görev `FAILED` değil **kısmi `DONE`** olur (`meta.note` ile). Her iddia URL +
SHA-256'lı artefakt ile ilişkilendirilir; artefakt kimliği içerik hash'inden türetilir
(`art_<sha256[:16]>`) ve ham içerik veritabanına girmez.

**Alternatifler.**
- *Yalnız süre sınırı*: basit, fakat token/bayt patlamasını ve maliyeti durdurmaz.
- *Yalnız adım sınırı*: döngüyü keser, fakat tek adımda dev indirme veya uzun bağlamı engellemez.
- *Sınırı modele bırakmak*: yerel modelin öz-denetimi güvenilir değil; bütçe kod tarafında kalmalı.
- *Bütçe aşımında `FAILED`*: elde kanıt varken yanıtı çöpe atar; kısmi rapor daha değerli.

**Sonuçlar.**
- ✅ Öngörülebilir maliyet ve süre (G4); bütçe aşımı görünür ve raporlanır (T5).
- ✅ Denetlenebilirlik (G6): olay günlüğü + artefakt hash'i ile her iddia yeniden üretilebilir (T10).
- ✅ İdempotency: aynı içerik iki kez yazılmaz (§9.3).
- ⚠️ Sayaçlar ve kısmi rapor mantığı döngünün her çıkış yolunda test edilmeli.
- ⚠️ Bütçe erken tükenirse yanıt kalitesi düşer; `meta.note` bunu kullanıcıya açıkça söyler.

## ADR-006 Yerel model zorunluluğu

**Bağlam.** Görev metinleri ve okunan sayfalar gizli/kişisel veri içerebilir (KVKK/GDPR). Ürün
hedeflerinden G3: hiçbir istek üçüncü taraf LLM API'sine gitmez, telemetri kapalı. Öte yandan yerel
model kalitesi ve donanım maliyeti bir kısıttır (§2.3).

**Karar.** Tüm akıl yürütme **yerel** bir modelde, OpenAI-uyumlu uç üzerinden çalışır (vLLM önerilir;
Ollama hızlı başlangıç). Model seçimi araç çağırma, Türkçe ve VRAM eksenlerinde yapılır; varsayılan
Qwen3-32B-AWQ, 32k bağlam. Bulut model API'si desteklenmez; `OTONOM_LLM_BASE_URL` yalnız yerel/izole
bir uca işaret eder.

**Alternatifler.**
- *Bulut API*: en yüksek kalite ve sıfır GPU yükü, fakat G3'ü ve veri egemenliğini ihlal eder.
- *Hibrit (hassas veri yerel, geri kalan bulut)*: esnek, fakat veri sınıflandırması ve sızıntı riski
  doğar; denetim ve uyum karmaşıklaşır.
- *Yalnız küçük model (8B)*: donanımı düşürür, fakat araç çağırma ve çok kaynaklı sentez kalitesi
  hedeflerin altına iner.

**Sonuçlar.**
- ✅ Veri dışarı çıkmaz; sabit maliyet, çevrimdışı çalışabilme, telemetri yok (G3).
- ✅ Model seçimi ve yükseltmesi kontrol altında; lisans doğrulaması yapılabilir.
- ⚠️ GPU (≥12 GB, önerilen 24 GB) ve model ağırlıkları için disk gerekir; CPU'da yavaştır.
- ⚠️ Yerel modelin araç çağırma güvenilirliği daha düşük: şema zorlaması, onarım turu ve
  deterministik doğrulama zorunlu (§5.5).
- ⚠️ Model lisansı (ör. Qwen3 Apache-2.0) ticari kullanım için ayrıca doğrulanmalıdır.
