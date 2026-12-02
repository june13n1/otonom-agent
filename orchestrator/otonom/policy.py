"""Erişim politikası: alan adı izinleri, SSRF koruması, robots.txt, hız sınırı.

Buradaki denetimler **araç katmanında**, modelin kararlarından bağımsız olarak
uygulanır. Model "şu URL'yi aç" dediğinde URL önce buradan geçer.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import socket
import time
import urllib.robotparser
from fnmatch import fnmatch
from urllib.parse import urlsplit

import httpx

from .config import Settings

log = logging.getLogger("otonom.policy")

_ALLOWED_SCHEMES = {"http", "https"}


class PolicyViolation(RuntimeError):
    """İstek politikaya takıldı; araç çağrısı ``ok=False`` ile döner."""


def _host_matches(host: str, patterns: list[str]) -> bool:
    host = host.lower().rstrip(".")
    for pattern in patterns:
        p = pattern.lower().strip()
        if not p:
            continue
        if p.startswith("*."):
            if host == p[2:] or host.endswith(p[1:]):
                return True
        elif fnmatch(host, p):
            return True
    return False


def _ip_is_public(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


class DomainPolicy:
    def __init__(self, settings: Settings):
        self.settings = settings
        self._robots: dict[str, tuple[urllib.robotparser.RobotFileParser | None, float]] = {}
        self._robots_ttl = 3600.0
        self._robots_lock = asyncio.Lock()
        self._http: httpx.AsyncClient | None = None

    # ------------------------------------------------------------------ URL
    def validate_url(self, url: str) -> str:
        """Şema/biçim/alan adı denetimi; normalleştirilmiş URL döner."""
        parts = urlsplit(url.strip())
        if parts.scheme.lower() not in _ALLOWED_SCHEMES:
            raise PolicyViolation(f"desteklenmeyen şema: {parts.scheme or '(yok)'}")
        if not parts.hostname:
            raise PolicyViolation("URL'de alan adı yok")
        if parts.username or parts.password:
            raise PolicyViolation("URL içinde kimlik bilgisi taşınamaz")
        host = parts.hostname.lower()
        if _host_matches(host, self.settings.denied_domains):
            raise PolicyViolation(f"alan adı reddedildi: {host}")
        if self.settings.allowed_domains and not _host_matches(host, self.settings.allowed_domains):
            raise PolicyViolation(f"alan adı izin listesinde değil: {host}")
        return parts.geturl()

    async def assert_public_host(self, url: str) -> None:
        """DNS çözümlemesi yapıp özel/ayrılmış IP'lere gidişi engeller (SSRF)."""
        if not self.settings.block_private_networks:
            return
        host = urlsplit(url).hostname or ""
        try:
            infos = await asyncio.to_thread(socket.getaddrinfo, host, None, proto=socket.IPPROTO_TCP)
        except socket.gaierror as exc:
            raise PolicyViolation(f"alan adı çözümlenemedi: {host}") from exc
        for info in infos:
            if not _ip_is_public(ipaddress.ip_address(info[4][0])):
                raise PolicyViolation(f"özel/ağ içi adrese gidiş engellendi: {host} -> {info[4][0]}")

    async def check(self, url: str) -> str:
        normalized = self.validate_url(url)
        await self.assert_public_host(normalized)
        if self.settings.respect_robots_txt and not await self.robots_allows(normalized):
            raise PolicyViolation(f"robots.txt izin vermiyor: {urlsplit(normalized).hostname}")
        return normalized

    # ------------------------------------------------------------------ robots
    async def robots_allows(self, url: str) -> bool:
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        parser = await self._get_robots(origin)
        if parser is None:
            return True
        user_agent = "OtonomAgent"
        try:
            return parser.can_fetch(user_agent, url)
        except Exception:  # noqa: BLE001 - bozuk robots dosyası işi durdurmasın
            return True

    async def _get_robots(self, origin: str) -> urllib.robotparser.RobotFileParser | None:
        now = time.monotonic()
        cached = self._robots.get(origin)
        if cached and now - cached[1] < self._robots_ttl:
            return cached[0]
        async with self._robots_lock:
            cached = self._robots.get(origin)
            if cached and now - cached[1] < self._robots_ttl:
                return cached[0]
            parser: urllib.robotparser.RobotFileParser | None
            try:
                client = await self._client()
                resp = await client.get(f"{origin}/robots.txt", timeout=8.0, follow_redirects=True)
                if resp.status_code >= 400:
                    parser = None
                else:
                    parser = urllib.robotparser.RobotFileParser()
                    parser.parse(resp.text.splitlines()[:2000])
            except (httpx.HTTPError, TimeoutError) as exc:
                log.debug("robots.txt alınamadı (%s): %s", origin, exc)
                parser = None
            self._robots[origin] = (parser, now)
            return parser

    async def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(
                timeout=httpx.Timeout(10.0),
                headers={"User-Agent": "OtonomAgent/0.1 (+https://example.invalid/bot)"},
                follow_redirects=True,
            )
        return self._http

    async def aclose(self) -> None:
        if self._http is not None:
            await self._http.aclose()
            self._http = None


class RateLimiter:
    """Alan adı başına kaba token bucket (yalnızca tek süreç içinde geçerli)."""

    def __init__(self, rps: float, burst: int):
        self.rps = max(rps, 0.01)
        self.burst = max(burst, 1)
        self._state: dict[str, tuple[float, float]] = {}
        self._lock = asyncio.Lock()

    async def acquire(self, host: str) -> None:
        async with self._lock:
            tokens, last = self._state.get(host, (float(self.burst), time.monotonic()))
            now = time.monotonic()
            tokens = min(self.burst, tokens + (now - last) * self.rps)
            wait = 0.0
            if tokens < 1.0:
                wait = (1.0 - tokens) / self.rps
                tokens = 0.0
            else:
                tokens -= 1.0
            self._state[host] = (tokens, now + wait)
        if wait > 0:
            await asyncio.sleep(wait)
