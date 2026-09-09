"""Proxy routing and environment trust remain compatible with HTTPX."""

import asyncio

import httpx
import pytest

from mpilot.acquisition.http import http_client, http_client_pool_lifespan


def clear_proxy_environment(monkeypatch):
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)


def test_proxy_and_no_proxy_route_requests_to_the_correct_transport(monkeypatch):
    clear_proxy_environment(monkeypatch)
    monkeypatch.setenv("HTTP_PROXY", "http://fixture-proxy.invalid:8080")
    monkeypatch.setenv("NO_PROXY", "direct.invalid")
    closed = []

    class EndpointTransport(httpx.AsyncBaseTransport):
        def __init__(self, *, proxy=None, **kwargs):
            self.endpoint = str(proxy.url) if proxy is not None else "direct"

        async def handle_async_request(self, request):
            return httpx.Response(200, json={"endpoint": self.endpoint})

        async def aclose(self):
            closed.append(self.endpoint)

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", EndpointTransport)

    async def scenario():
        async with http_client_pool_lifespan():
            for _ in range(2):
                async with http_client() as client:
                    proxied = await client.get("http://proxied.invalid/resource")
                    direct = await client.get("http://direct.invalid/resource")
                    assert proxied.json()["endpoint"] == "http://fixture-proxy.invalid:8080"
                    assert direct.json()["endpoint"] == "direct"
            assert closed == []
        assert sorted(closed) == ["direct", "http://fixture-proxy.invalid:8080"]

    asyncio.run(scenario())


def test_trust_env_false_ignores_environment_certificate_and_does_not_change_trusted_calls(monkeypatch, tmp_path):
    clear_proxy_environment(monkeypatch)
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "missing-certificate.pem"))

    async def scenario():
        async with http_client_pool_lifespan():
            async with http_client(trust_env=False):
                pass
            with pytest.raises(FileNotFoundError):
                async with http_client(trust_env=True):
                    pass

    asyncio.run(scenario())
