"""Rotación de API keys de Gemini: varias claves por fichero y failover por cuota."""

import asyncio
import os
import tempfile

import httpx
import pytest

from nebula.core import gemini_keys
from nebula.core.smac_gemini import _build_request_body, gemini_json_completion

_FORMAT = {"type": "json_schema", "json_schema": {"name": "x", "schema": {"type": "object"}}}
_MESSAGES = [{"role": "user", "content": "hola"}]


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch, tmp_path):
    gemini_keys.reset_key_cooldowns()
    for name in ("GEMINI_API_KEYS", "GEMINI_API_KEY", "GOOGLE_API_KEY", "GEMINI_APIKEY_FILE",
                 "GEMINI_API_KEYS_FILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)
    yield
    gemini_keys.reset_key_cooldowns()


def _ok(text='{"reply": "ok"}'):
    return httpx.Response(
        200,
        json={
            "candidates": [
                {"content": {"parts": [{"text": text}], "role": "model"}, "finishReason": "STOP"}
            ]
        },
    )


def _run(handler, api_key="k1\nk2", model="gemini-3.5-flash"):
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        return asyncio.run(
            gemini_json_completion(
                messages=_MESSAGES,
                model=model,
                api_key=api_key,
                response_format=_FORMAT,
                http_client=client,
            )
        )
    finally:
        asyncio.run(client.aclose())


def test_key_file_has_one_key_per_line(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEYS", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    with tempfile.NamedTemporaryFile("w", delete=False) as handle:
        handle.write("# comentario\n\n  key-a  \nkey-b\n")
        path = handle.name
    try:
        monkeypatch.setenv("GEMINI_APIKEY_FILE", path)
        assert gemini_keys.discover_gemini_keys() == ["key-a", "key-b"]
        assert gemini_keys.current_gemini_key() == "key-a"
    finally:
        os.unlink(path)


def test_env_accepts_multiple_keys_and_dedupes(monkeypatch):
    monkeypatch.delenv("GEMINI_APIKEY_FILE", raising=False)
    monkeypatch.delenv("GEMINI_API_KEYS_FILE", raising=False)
    monkeypatch.setenv("GEMINI_API_KEYS", "a, b\nc")
    monkeypatch.setenv("GEMINI_API_KEY", "b\nc")
    monkeypatch.setenv("GOOGLE_API_KEY", "d")
    assert gemini_keys.discover_gemini_keys() == ["a", "b", "c", "d"]


def test_rotates_to_next_key_on_quota_429():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        key = request.headers.get("x-goog-api-key")
        seen.append(key)
        if key == "k1":
            return httpx.Response(429, json={"error": {"code": 429, "message": "quota"}})
        return _ok()

    data = _run(handler)
    assert data == {"reply": "ok"}
    assert seen == ["k1", "k2"]
    assert gemini_keys.key_on_cooldown("k1")


def test_rotates_to_next_model_when_all_keys_exhausted(monkeypatch):
    monkeypatch.setenv("SMAC_GEMINI_FALLBACK_MODELS", "fallback-a")
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if "/models/gemini-3.5-flash:" in str(request.url):
            return httpx.Response(429, json={"error": {"code": 429, "message": "quota"}})
        return _ok('{"reply": "from-fallback"}')

    data = _run(handler)

    assert data == {"reply": "from-fallback"}
    assert any("/models/fallback-a:" in url for url in seen)


def test_invalid_key_is_skipped(monkeypatch):
    monkeypatch.setenv("SMAC_GEMINI_FALLBACK_MODELS", "fallback-a")
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        key = request.headers.get("x-goog-api-key")
        seen.append((key, str(request.url)))
        if key == "k1":
            return httpx.Response(401, json={"error": {"code": 401, "message": "bad key"}})
        return _ok()

    assert _run(handler) == {"reply": "ok"}
    assert [key for key, _url in seen] == ["k1", "k2"]
    assert gemini_keys.key_on_cooldown("k1")


def test_request_body_still_maps_schema():
    body = _build_request_body(
        messages=_MESSAGES,
        model="gemini-3.5-flash",
        response_format=_FORMAT,
        reasoning_effort="medium",
        temperature=0.2,
        top_p=1.0,
        max_completion_tokens=100,
    )
    assert body["contents"][0]["parts"][0]["text"] == "hola"
