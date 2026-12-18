import json
import sys
from importlib import import_module
from types import SimpleNamespace

import pytest

np = pytest.importorskip("numpy", reason="install the optional gigaam-stream extra")
Model = import_module("freefall.audio.gigaam_onnx").Model


class Node:
    def __init__(self, name, type_="tensor(float)"):
        self.name, self.type = name, type_


def _session(kind, observed):
    class Session:
        def get_inputs(self):
            inputs = {
                "frontend": [Node("features"), Node("feature_lengths", "tensor(int64)")],
                "step": [
                    Node("features"),
                    Node("feature_lengths", "tensor(int64)"),
                    Node("position", "tensor(int64)"),
                    Node("cache_valid", "tensor(int64)"),
                ],
                "decoder": [Node("x", "tensor(int64)"), Node("hi"), Node("ci")],
                "joint": [Node("enc"), Node("dec")],
            }
            return inputs[kind]

        def get_outputs(self):
            outputs = {
                "frontend": [Node("pre_encoded"), Node("encoded_lengths", "tensor(int64)")],
                "step": [
                    Node("encoded"),
                    Node("encoded_lengths", "tensor(int64)"),
                    Node("next_position", "tensor(int64)"),
                    Node("next_cache_valid", "tensor(int64)"),
                ],
                "decoder": [Node("dec"), Node("ho"), Node("co")],
                "joint": [Node("joint")],
            }
            return outputs[kind]

        def run(self, _outputs, feeds):
            if kind == "frontend":
                observed.setdefault("mel_shapes", []).append(feeds["features"].shape)
                mel_length = int(feeds["feature_lengths"][0])
                observed.setdefault("mel_lengths", []).append(mel_length)
                encoded_length = (mel_length + 3) // 4
                return [np.zeros((1, 4, 768), np.float32), np.array([encoded_length], np.int64)]
            if kind == "step":
                observed.setdefault("encoder_features", []).append(feeds["features"].shape)
                observed.setdefault("encoder_lengths", []).append(feeds["feature_lengths"].tolist()[0])
                return [
                    np.ones((1, 768, 4), np.float32),
                    feeds["feature_lengths"].copy(),
                    np.array([1], np.int64),
                    np.array([1], np.int64),
                ]
            if kind == "decoder":
                observed.setdefault("predictor_tokens", []).append(feeds["x"].tolist())
                return [
                    np.zeros((1, 1, 320), np.float32),
                    np.zeros((1, 1, 320), np.float32),
                    np.zeros((1, 1, 320), np.float32),
                ]
            observed.setdefault("joint_shapes", []).append((feeds["enc"].shape, feeds["dec"].shape))
            logits = np.full((1, 1, 1, 1025), -1, np.float32)
            logits[..., 5 if len(observed["joint_shapes"]) == 1 else 1024] = 1
            return [logits]

    return Session()


def test_official_fixed_context_export_splits_and_flushes_final_packet(monkeypatch, tmp_path):
    observed = {}
    graph_names = {
        "frontend": "v4_rnnt_160ms_stream_frontend.onnx",
        "step": "v4_rnnt_160ms_stream_step.onnx",
        "decoder": "v4_rnnt_160ms_e2e_decoder.onnx",
        "joint": "v4_rnnt_160ms_e2e_joint.onnx",
        "tokenizer": "v4_rnnt_160ms_e2e_tokenizer.model",
    }
    for name in graph_names.values():
        (tmp_path / name).touch()
    (tmp_path / "v4_rnnt_160ms.streaming.json").write_text(
        json.dumps(
            {
                "model_name": "v4_rnnt_160ms",
                "future_context_ms": 160,
                "batched": False,
                "subsampling_factor": 4,
                "frame_shift_ms": 40.0,
                "encoder_dim": 768,
                "frontend": {"file": graph_names["frontend"], "states": []},
                "step": {"file": graph_names["step"]},
                "states": [],
            }
        ),
        encoding="utf-8",
    )

    sessions = {name: _session(name, observed) for name in graph_names if name != "tokenizer"}

    class Options:
        pass

    class Runtime:
        SessionOptions = Options
        ExecutionMode = SimpleNamespace(ORT_SEQUENTIAL="sequential")

        @staticmethod
        def InferenceSession(path, **_kwargs):
            name = next(key for key, value in graph_names.items() if key != "tokenizer" and path.endswith(value))
            return sessions[name]

    class Tokenizer:
        def load(self, _path):
            return True

        def get_piece_size(self):
            return 1024

        def decode(self, values):
            return " ".join(map(str, values))

    monkeypatch.setitem(sys.modules, "onnxruntime", Runtime)
    monkeypatch.setitem(sys.modules, "sentencepiece", SimpleNamespace(SentencePieceProcessor=Tokenizer))
    model = Model(tmp_path / "v4_rnnt_160ms.streaming.json")
    utterance = model.new_utterance()
    # 17 full STFT frames: one full 160 ms context packet plus one real tail
    # frame. Every frontend call has fixed packet length and carries true length.
    samples = np.ones(2880, np.float32)
    assert utterance.feed(samples[:1600]) == ""
    assert utterance.feed(samples[1600:], final=True) == "5"
    assert observed["mel_shapes"] == [(1, 64, 16), (1, 64, 16)]
    assert observed["mel_lengths"] == [16, 1]
    assert observed["encoder_lengths"] == [4, 1]
    assert observed["encoder_features"] == [(1, 4, 768), (1, 4, 768)]
    assert observed["predictor_tokens"] == [[[1024]], [[5]]]
    assert observed["joint_shapes"] == [((1, 768, 1), (1, 320, 1))] * 6
    next_utterance = model.new_utterance()
    assert next_utterance.tokens == []
    assert next_utterance.previous is None


def test_wrapper_resampler_keeps_chunks_and_flushes_tail(monkeypatch):
    import asyncio

    GigaAMStream = import_module("freefall.audio.gigaam_stream").GigaAMStream
    owner = object.__new__(GigaAMStream)
    owner._lock = __import__("threading").Lock()
    calls = []

    class Resampler:
        def __init__(self, *args, **kwargs):
            calls.append(("init", args, kwargs))

        def resample_chunk(self, samples, *, last):
            calls.append((last, samples.copy()))
            return samples

    class Utterance:
        def __init__(self):
            self.samples = []

        def feed(self, samples, *, final):
            self.samples.extend(samples.tolist())
            return f"{len(self.samples)}:{final}"

    decoder = Utterance()
    owner._load = lambda: SimpleNamespace(new_utterance=lambda: decoder)
    monkeypatch.setitem(sys.modules, "soxr", SimpleNamespace(ResampleStream=Resampler))
    from freefall.audio.gigaam_stream import Speech

    async def run():
        speech = Speech(owner, 24000)
        assert await speech.feed(b"\x00\x40") == "1:False"
        assert await speech.feed(b"\x00\x20", final=True) == "2:True"

    asyncio.run(run())
    assert [call[0] for call in calls[1:]] == [False, True]
    assert calls[1][1].tolist() == [0.5]
    assert calls[2][1].tolist() == [0.25]
