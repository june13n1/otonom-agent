"""Bağımlılıksız HTML → Markdown dönüştürücü (stdlib ``html.parser``).

Camoufox yerel kipinde ham HTML'i planlayıcıya/metne çevirmek için kullanılır.
Mükemmel değil; okunabilir metin, başlık, liste ve bağlantı yapısını korumayı
hedefler.
"""

from __future__ import annotations

import re
from html.parser import HTMLParser

_SKIP = {"script", "style", "noscript", "svg", "head", "nav", "footer", "form", "iframe"}
_BLOCK = {"p", "div", "section", "article", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "pre"}


class _Extractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip_depth = 0
        self._href: str | None = None
        self._link_text: list[str] = []
        self._in_pre = False
        self._list_depth = 0

    # ------------------------------------------------------------------ helpers
    def _newline(self, n: int = 1) -> None:
        if self.parts and not self.parts[-1].endswith("\n" * n):
            self.parts.append("\n" * n)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr = dict(attrs)
        if tag in _SKIP:
            self._skip_depth += 1
            return
        if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self._newline(2)
            self.parts.append("#" * int(tag[1]) + " ")
        elif tag == "p":
            self._newline(2)
        elif tag == "br":
            self.parts.append("\n")
        elif tag == "li":
            self._newline()
            self.parts.append("  " * self._list_depth + "- ")
        elif tag in ("ul", "ol"):
            self._list_depth += 1
            self._newline()
        elif tag == "pre":
            self._in_pre = True
            self.parts.append("\n```\n")
        elif tag == "a":
            self._href = attr.get("href")
            self._link_text = []
        elif tag in ("strong", "b"):
            self.parts.append("**")
        elif tag in ("em", "i"):
            self.parts.append("*")
        elif tag == "img" and attr.get("alt"):
            self.parts.append(f"![{attr['alt']}]")
        elif tag == "table":
            self._newline(2)

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIP:
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if tag in ("h1", "h2", "h3", "h4", "h5", "h6", "p", "table", "blockquote"):
            self._newline(2)
        elif tag == "pre":
            self._in_pre = False
            self.parts.append("\n```\n")
        elif tag in ("ul", "ol"):
            self._list_depth = max(0, self._list_depth - 1)
            self._newline()
        elif tag == "a":
            text = "".join(self._link_text).strip()
            if self._href and text:
                href = self._href if self._href.startswith(("http://", "https://")) else ""
                self.parts.append(f" [{text}]({href})" if href else f" {text}")
            self._href = None
            self._link_text = []
        elif tag in ("strong", "b"):
            self.parts.append("**")
        elif tag in ("em", "i"):
            self.parts.append("*")

    def handle_data(self, data: str) -> None:
        if self._skip_depth:
            return
        if self._href is not None:
            self._link_text.append(data)
            return
        text = data if self._in_pre else re.sub(r"[ \t\r\f\v]+", " ", data)
        if text.strip():
            self.parts.append(text)


def html_to_markdown(html: str) -> str:
    parser = _Extractor()
    try:
        parser.feed(html)
        parser.close()
    except Exception:  # noqa: BLE001 - bozuk HTML'de kısmi sonuç yeterli
        pass
    out = "".join(parser.parts)
    out = re.sub(r"[ \t]+\n", "\n", out)
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out.strip()
