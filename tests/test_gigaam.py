import asyncio
import sys
import threading
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from freefall.audio import gigaam, make_stt
from freefall.config import Config
from freefall.decide.base import addressed_to_agent
from freefall.decide.local import LocalDecider, risk_level
from freefall.server.session import Session


@pytest.fixture
def model_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("FREEFALL_GIGAAM_DIR", str(tmp_path))
    monkeypatch.setattr(gigaam, "find_spec", lambda name: True)
    for filename in gigaam.FILES.values():
        (tmp_path / filename).touch()
    return tmp_path


def test_missing_local_setup_fails_before_listening(model_dir, monkeypatch):
    with pytest.raises(ValueError, match="gigaam:v4"):
        make_stt("gigaam:v3", Config())
    (model_dir / "tokens.txt").unlink()
    with pytest.raises(RuntimeError, match="tokens.txt"):
        make_stt("gigaam:v4", Config())
    monkeypatch.setattr(gigaam, "find_spec", lambda name: None)
    with pytest.raises(RuntimeError, match="extra"):
        make_stt("gigaam:v4", Config())


def test_bilingual_session_loads_once_off_loop(model_dir, monkeypatch):
    runtime = Mock()
    numpy = MagicMock()
    monkeypatch.setitem(sys.modules, "sherpa_onnx", runtime)
    monkeypatch.setitem(sys.modules, "numpy", numpy)
    factory = runtime.OfflineRecognizer.from_transducer
    recognizer = Mock()
    main = threading.get_ident()

    def load(**kwargs):
        assert threading.get_ident() != main
        assert kwargs["feature_dim"] == 64
        assert kwargs["sample_rate"] == 16000
        return recognizer

    factory.side_effect = load
    first, second = Mock(), Mock()
    first.result.text = " Открой календарь. "
    second.result.text = "Open Calendar."
    recognizer.create_stream.side_effect = [first, second]

    async def run():
        session = Session(Config(stt="gigaam:v4"))
        session.start = AsyncMock()
        await session.listen(b"\x10\x20" * 2400)
        await session.listen(b"\x10\x20" * 4800)
        assert session.last_error is None
        assert [c.args[0] for c in session.start.await_args_list] == [
            "Открой календарь.",
            "Open Calendar.",
        ]

    asyncio.run(run())
    factory.assert_called_once()
    assert first.accept_waveform.call_args.args[0] == 24000
    assert second.accept_waveform.call_args.args[0] == 24000
    assert recognizer.decode_stream.call_count == 2


def test_empty_and_malformed_pcm(model_dir):
    stt = make_stt("gigaam:v4", Config())
    assert asyncio.run(stt.transcribe(b"", 16000)) == ""
    for pcm, rate in [(b"x", 16000), (bytes(2), 0)]:
        with pytest.raises(ValueError, match="PCM16"):
            asyncio.run(stt.transcribe(pcm, rate))


@pytest.mark.parametrize(
    "text, expected",
    [
        ("Открой календарь и покажи встречи на завтра.", True),
        ("Пожалуйста, найдите GitHub Desktop.", True),
        ("Следующая вкладка.", True),
        ("Не открывай календарь.", False),
        ("Она сказала: открой календарь.", False),
        ("Встретимся завтра.", False),
    ],
)
def test_russian_addressing(text, expected):
    (answer,) = asyncio.run(LocalDecider().decide([addressed_to_agent()], text=text))
    assert (answer.probability >= 0.5) is expected


@pytest.mark.parametrize("text", ["Отправь письмо", "Удалить", "Оплатите заказ", "Введи пароль"])
def test_russian_sensitive_actions_are_high_risk(text):
    assert risk_level(text) == 4


@pytest.mark.parametrize("spec", ["gigaam:v4", "gigaam:v4-stream"])
def test_serve_keeps_keyless_local_speech(spec, monkeypatch):
    from freefall.cli import serve_notes

    monkeypatch.setattr(Config, "api_key", lambda self, vendor: None)
    cfg = Config(provider="openai-compatible:custom", decider="local", stt=spec)
    serve_notes(cfg)
    assert cfg.stt == spec


def test_doctor_checks_local_gigaam_files(model_dir):
    from freefall.cli import voice_check

    cfg = Config(stt="gigaam:v4")
    assert voice_check(cfg) == ("gigaam:v4, audio stays on this device: ready", None)
    (model_dir / "tokens.txt").unlink()
    assert "tokens.txt" in voice_check(cfg)[1]
