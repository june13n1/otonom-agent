"""Mimari diyagramını (diagrams/mimari.png) Pillow ile üretir.

Bağımlılık: yalnızca Pillow. Çalıştırma:  python make_diagram.py
"""

from __future__ import annotations

import math
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

W, H = 1500, 1480
BG = "#ffffff"
INK = "#0f172a"
MUTED = "#64748b"
GRID = "#e2e8f0"

C_UI = "#2563eb"
C_ORCH = "#7c3aed"
C_TOOL = "#d97706"
C_MODEL = "#059669"
C_DATA = "#475569"
C_NET = "#0ea5e9"
C_WARN = "#dc2626"

FONT_DIR = Path("C:/Windows/Fonts")


def _font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    candidates = ["segoeuib.ttf", "arialbd.ttf"] if bold else ["segoeui.ttf", "arial.ttf"]
    for name in candidates:
        path = FONT_DIR / name
        if path.exists():
            return ImageFont.truetype(str(path), size)
    return ImageFont.load_default(size)


F_TITLE = _font(34, True)
F_SUB = _font(17)
F_BAND = _font(15, True)
F_BOX = _font(19, True)
F_SUB_BOX = _font(14)
F_SMALL = _font(13)
F_TINY = _font(12)
F_CHIP = _font(15, True)


def rounded(d: ImageDraw.ImageDraw, box, radius: int, fill: str, outline: str | None = None, width: int = 2) -> None:
    d.rounded_rectangle(box, radius=radius, fill=fill, outline=outline, width=width)


def center_text(d: ImageDraw.ImageDraw, box, lines, font, fill=INK, gap: int = 2) -> None:
    if isinstance(lines, str):
        lines = [lines]
    heights = [d.textbbox((0, 0), line, font=font)[3] for line in lines]
    total = sum(heights) + gap * (len(lines) - 1)
    y = box[1] + (box[3] - box[1] - total) / 2
    for line, h in zip(lines, heights, strict=True):
        width = d.textbbox((0, 0), line, font=font)[2]
        d.text((box[0] + (box[2] - box[0] - width) / 2, y), line, font=font, fill=fill)
        y += h + gap


def band(d, box, label: str, color: str) -> None:
    rounded(d, box, 18, "#fbfcfe", GRID, 2)
    d.rectangle((box[0] + 1, box[1] + 1, box[0] + 7, box[3] - 1), fill=color)
    d.text((box[0] + 18, box[1] + 10), label, font=F_BAND, fill=color)


def box(d, box_, title, subtitle, color, fill="#ffffff", title_font=F_BOX, sub_font=F_SUB_BOX) -> None:
    rounded(d, box_, 12, fill, color, 2)
    cy = box_[1] + 14
    tw = d.textbbox((0, 0), title, font=title_font)[2]
    d.text((box_[0] + (box_[2] - box_[0] - tw) / 2, cy), title, font=title_font, fill=INK)
    if subtitle:
        sub = [subtitle] if isinstance(subtitle, str) else subtitle
        y = cy + 26
        for line in sub:
            lw = d.textbbox((0, 0), line, font=sub_font)[2]
            d.text((box_[0] + (box_[2] - box_[0] - lw) / 2, y), line, font=sub_font, fill=MUTED)
            y += 19


def arrow(d, start, end, color, width: int = 3, label: str | None = None, both: bool = False, label_dx: int = 0) -> None:
    d.line([start, end], fill=color, width=width)
    _head(d, start, end, color, width)
    if both:
        _head(d, end, start, color, width)
    if label:
        mx, my = (start[0] + end[0]) / 2 + label_dx, (start[1] + end[1]) / 2
        tw = d.textbbox((0, 0), label, font=F_TINY)[2]
        d.rectangle((mx - tw / 2 - 5, my - 10, mx + tw / 2 + 5, my + 10), fill=BG)
        d.text((mx - tw / 2, my - 8), label, font=F_TINY, fill=MUTED)


def _head(d, start, end, color, width: int) -> None:
    angle = math.atan2(end[1] - start[1], end[0] - start[0])
    size = 11 + width * 1.2
    left = (end[0] - size * math.cos(angle - 0.42), end[1] - size * math.sin(angle - 0.42))
    right = (end[0] - size * math.cos(angle + 0.42), end[1] - size * math.sin(angle + 0.42))
    d.polygon([end, left, right], fill=color)


def build() -> Image.Image:
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)

    # ---------------------------------------------------------------- başlık
    d.text((60, 34), "OTONOM — Otonom Ajan Mimarisi", font=F_TITLE, fill=INK)
    d.text(
        (60, 82),
        "Yerel LLM orkestratörü · SearXNG · Crawl4AI · Camoufox · tek GPU, veri dışarı çıkmaz",
        font=F_SUB,
        fill=MUTED,
    )
    d.line((60, 112, W - 60, 112), fill=GRID, width=2)

    # ---------------------------------------------------------------- arayüz
    band(d, (60, 130, 1000, 280), "ARAYÜZ", C_UI)
    box(d, (85, 170, 370, 250), "REST API · SSE", [":8077 · FastAPI", "/tasks · /events"], C_UI)
    box(d, (395, 170, 680, 250), "CLI", ["otonom run / serve", "health · tools"], C_UI)
    box(d, (705, 170, 975, 250), "Kullanıcı / dış sistem", ["görev tanımı", "onay · iptal"], C_UI)

    # ---------------------------------------------------------------- orkestrasyon
    band(d, (60, 310, 1000, 625), "ORKESTRASYON (kod)", C_ORCH)
    box(d, (85, 350, 505, 455), "AgentLoop", ["durum makinesi", "bütçe · fallback · kayıt"], C_ORCH)
    box(d, (535, 350, 975, 455), "Planner", ["plan → karar → sentez", "şema doğrulama · onarım"], C_ORCH)
    box(d, (85, 480, 285, 600), "BudgetGuard", ["adım · token", "süre · bayt"], C_ORCH)
    box(d, (300, 480, 500, 600), "DomainPolicy", ["SSRF · robots", "alan adı · hız"], C_ORCH)
    box(d, (515, 480, 745, 600), "safety", ["enjeksiyon taraması", "temizleme · redaksiyon"], C_ORCH)
    box(d, (760, 480, 975, 600), "ToolRegistry", ["şema + politika", "araç dağıtımı"], C_ORCH)

    # ---------------------------------------------------------------- araçlar
    band(d, (60, 655, 1000, 1025), "ARAÇ KATMANI", C_TOOL)
    box(d, (85, 695, 290, 835), "search", ["SearXNG :8080", "0,5–1,5 s"], C_TOOL)
    box(d, (310, 695, 515, 835), "read", ["Crawl4AI :11235", "1–5 s"], C_TOOL)
    box(d, (535, 695, 740, 835), "browse", ["Camoufox :8088", "5–30 s"], C_TOOL)
    box(d, (760, 695, 975, 835), "extract", ["yerel LLM", "şemalı alan"], C_TOOL)

    d.text((85, 850), "sorgu → URL listesi", font=F_TINY, fill=MUTED)
    d.text((310, 850), "HTML → temiz Markdown", font=F_TINY, fill=MUTED)
    d.text((535, 850), "JS · tıklama · form", font=F_TINY, fill=MUTED)
    d.text((760, 850), "alan çıkarımı (ham metin)", font=F_TINY, fill=MUTED)

    arrow(d, (110, 925), (950, 925), C_TOOL, 3, "seçim merdiveni: ucuz → pahalı")
    d.text((85, 960), "her araç: guard_url() → validate · DNS/SSRF · robots · hız sınırı", font=F_SMALL, fill=INK)

    # ---------------------------------------------------------------- internet
    band(d, (60, 1055, 1000, 1160), "İNTERNET (egress)", C_NET)
    d.text((85, 1095), "hedef siteler · robots.txt · alan adı allowlist · hız sınırı (rps)", font=F_SUB_BOX, fill=MUTED)
    d.text((85, 1120), "v1: indirme yok, yalnız okuma; hesap açma/ödeme kapsam dışı", font=F_TINY, fill=MUTED)

    # ---------------------------------------------------------------- veri
    band(d, (60, 1190, 1000, 1375), "VERİ / PLATFORM", C_DATA)
    box(d, (85, 1230, 375, 1345), "SQLite (WAL)", ["tasks · events", "url_cache"], C_DATA)
    box(d, (390, 1230, 680, 1345), "Artefakt deposu", ["art_<sha256>", "Markdown · PNG"], C_DATA)
    box(d, (695, 1230, 975, 1345), "Docker Compose", ["4 servis + model", "profil: gpu / cpu"], C_DATA)

    # ---------------------------------------------------------------- model paneli
    band(d, (1030, 310, 1440, 1375), "YEREL MODEL", C_MODEL)
    box(d, (1055, 350, 1415, 440), "vLLM / Ollama :8000", ["OpenAI-uyumlu API"], C_MODEL)
    box(d, (1055, 455, 1415, 545), "Qwen3-32B · AWQ", ["32k bağlam · ~20 GB VRAM"], C_MODEL)
    box(d, (1055, 565, 1415, 630), "Planlayıcı rolü", [], C_MODEL, fill="#f0fdf4")
    box(d, (1055, 645, 1415, 710), "Çıkarıcı rolü", [], C_MODEL, fill="#f0fdf4")
    box(d, (1055, 725, 1415, 790), "Sentezci rolü", [], C_MODEL, fill="#f0fdf4")
    box(d, (1055, 810, 1415, 905), "Şema zorlamalı JSON", ["guided decoding", "onarım turu (1)"], C_MODEL)
    box(d, (1055, 925, 1415, 1015), "Ham web metni?", ["yalnız çıkarıcı görür"], C_WARN, fill="#fef2f2")
    box(d, (1055, 1035, 1415, 1120), "Bütçe", ["2k çıkış / çağrı", "~40k token / görev"], C_MODEL)
    d.text((1055, 1150), "Rol ayrımı = yetki ayrımı:", font=F_SMALL, fill=INK)
    d.text((1055, 1172), "planlayıcı içerik görmez,", font=F_TINY, fill=MUTED)
    d.text((1055, 1192), "içerik gören araç çağıramaz.", font=F_TINY, fill=MUTED)
    d.text((1055, 1225), "Akış: karar / şema-JSON", font=F_TINY, fill=MUTED)
    d.text((1055, 1255), "Model çökerse: görev FAILED,", font=F_TINY, fill=MUTED)
    d.text((1055, 1275), "elde edilen kanıt korunur.", font=F_TINY, fill=MUTED)

    # ---------------------------------------------------------------- oklar
    arrow(d, (530, 280), (530, 310), C_ORCH)
    arrow(d, (530, 625), (530, 655), C_TOOL)
    arrow(d, (530, 1025), (530, 1055), C_NET)
    arrow(d, (975, 405), (1055, 405), C_MODEL, width=4, both=True)
    arrow(d, (975, 765), (1055, 690), C_MODEL, width=2)

    # renk açıklaması
    d.text((60, 1400), "mavi: arayüz   ·   mor: orkestrasyon   ·   amber: araçlar   ·   yeşil: model   ·   gri: veri",
           font=F_TINY, fill=MUTED)
    d.text((60, 1424), "OTONOM v1.0 · docs/mimari.md · docs/arac-sozlesmeleri.md · docs/isletme.md",
           font=F_TINY, fill=MUTED)

    return img


if __name__ == "__main__":
    out = Path(__file__).resolve().parent / "mimari.png"
    build().save(out, format="PNG", optimize=True)
    print(f"yazıldı: {out}")
