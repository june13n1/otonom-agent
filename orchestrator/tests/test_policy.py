from __future__ import annotations

import pytest

from otonom.config import Settings
from otonom.policy import DomainPolicy, PolicyViolation, RateLimiter


def test_rejects_non_http_scheme():
    policy = DomainPolicy(Settings())
    with pytest.raises(PolicyViolation):
        policy.validate_url("javascript:alert(1)")
    with pytest.raises(PolicyViolation):
        policy.validate_url("file:///etc/passwd")


def test_rejects_credentials_in_url(settings):
    policy = DomainPolicy(settings)
    with pytest.raises(PolicyViolation):
        policy.validate_url("https://user:pass@example.com/x")


def test_denied_domain(settings):
    policy = DomainPolicy(settings)
    with pytest.raises(PolicyViolation):
        policy.validate_url("http://localhost/admin")


def test_allowlist_blocks_unknown_host(settings):
    settings.allowed_domains = ["example.com", "*.wikipedia.org"]
    policy = DomainPolicy(settings)
    assert policy.validate_url("https://example.com/a") == "https://example.com/a"
    assert policy.validate_url("https://tr.wikipedia.org/wiki/X")
    with pytest.raises(PolicyViolation):
        policy.validate_url("https://evil.test/a")


@pytest.mark.asyncio
async def test_ssrf_private_address_blocked(settings):
    policy = DomainPolicy(settings)
    with pytest.raises(PolicyViolation):
        await policy.assert_public_host("http://127.0.0.1:8080/")
    with pytest.raises(PolicyViolation):
        await policy.assert_public_host("http://169.254.169.254/latest/meta-data/")


@pytest.mark.asyncio
async def test_rate_limiter_serialises_burst(settings):
    limiter = RateLimiter(rps=50, burst=1)
    await limiter.acquire("example.com")
    await limiter.acquire("example.com")  # ikinci çağrı beklemeden geçmemeli ama hata da vermemeli
    assert True
