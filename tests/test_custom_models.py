import asyncio

import pytest

from freefall.config import Config


def test_http_approval_is_specific_to_the_service_and_url(monkeypatch):
    cfg = Config(stt="remote-stt:whisper")
    monkeypatch.delenv("FREEFALL_ALLOW_CLEARTEXT_BASE_URL", raising=False)
    url = "http://speech.example:9080/custom/v1"
    monkeypatch.setenv("FREEFALL_REMOTE_STT_BASE_URL", url)
    monkeypatch.setenv("FREEFALL_OPENAI_COMPATIBLE_BASE_URL", url)
    with pytest.raises(ValueError, match="cleartext"):
        cfg.base_url("remote-stt")
    monkeypatch.setenv("FREEFALL_REMOTE_STT_ALLOW_HTTP", url)
    assert cfg.base_url("remote-stt") == url
    with pytest.raises(ValueError, match="cleartext"):
        cfg.base_url("openai-compatible")
    monkeypatch.setenv("FREEFALL_REMOTE_STT_BASE_URL", url + "/other")
    with pytest.raises(ValueError, match="cleartext"):
        cfg.base_url("remote-stt")


def test_custom_requests_use_independent_credentials_routes_and_models(monkeypatch):
    import json

    import httpx

    from freefall.audio.stt import make_stt
    from freefall.providers.openai_compatible import create
    from freefall.types import Message

    async def run():
        cfg = Config(stt="remote-stt:whisper")
        monkeypatch.setenv("OPENAI_COMPATIBLE_API_KEY", "vision-test")
        monkeypatch.setenv("REMOTE_STT_API_KEY", "speech-test")
        monkeypatch.setenv("FREEFALL_OPENAI_COMPATIBLE_BASE_URL", "https://example.org/v1")
        monkeypatch.setenv("FREEFALL_REMOTE_STT_BASE_URL", "http://localhost:9032/speech/v1")
        paths = []

        def respond(request):
            paths.append(str(request.url))
            if request.url.host == "localhost":
                assert request.headers["authorization"] == "Bearer speech-test"
                assert b'name="model"\r\n\r\nwhisper' in request.content
                return httpx.Response(200, json={"text": "ok"})
            assert request.headers["authorization"] == "Bearer vision-test"
            assert json.loads(request.content)["model"] == "vision"
            return httpx.Response(200, text='data: {"choices":[{"delta":{"content":"ok"}}]}\n\ndata: [DONE]\n\n')

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            monkeypatch.setattr("freefall.audio.stt.client", lambda _: client)
            monkeypatch.setattr("freefall.providers._http.client", lambda _: client)
            assert await make_stt(cfg.stt, cfg).transcribe(bytes(48000), 24000) == "ok"
            assert [part async for part in create("vision", cfg).stream([Message("user", "test")])] == ["ok"]
        assert paths == [
            "http://localhost:9032/speech/v1/audio/transcriptions",
            "https://example.org/v1/chat/completions",
        ]

    asyncio.run(run())
