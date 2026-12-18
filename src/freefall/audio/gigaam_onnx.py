"""Small NumPy/ONNX Runtime adapter for the official GigaAM v4 stream export.

The export format and state transitions follow GigaAM commit
323ca6982c2238f9a7dd728e769dce09e1bcb908 (MIT): ``gigaam/utils.py``
``_export_streaming`` and ``_state_schema``, ``gigaam/onnx_utils.py``
``_Encoder.forward_many``, ``gigaam/streaming.py`` ``_features`` and
``gigaam/decoding.py`` ``RNNTGreedyDecoding.decode``. This module intentionally
does not import that package, PyTorch, or torchaudio.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path


_CONTEXTS_MS = {160, 320, 640}
_SAMPLE_RATE = 16000
_N_FFT = 320
_HOP = 160
_N_MELS = 64
_ENCODER_DIM = 768
_SUBSAMPLING = 4
_PRED_HIDDEN = 320
_PRED_LAYERS = 1
_VOCAB_SIZE = 1024
_BLANK = _VOCAB_SIZE
_MAX_SYMBOLS = 10


def _inside(root: Path, path: Path) -> Path:
    resolved = path.resolve(strict=True)
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"model file escapes export directory: {path.name}") from exc
    if not resolved.is_file():
        raise ValueError(f"model file is not a regular file: {path.name}")
    return resolved


def _np_dtype(value: str):
    import numpy as np

    try:
        dtype = np.dtype(value)
    except TypeError as exc:
        raise ValueError(f"unsupported manifest dtype: {value}") from exc
    if dtype not in (np.dtype("float16"), np.dtype("float32"), np.dtype("float64")):
        raise ValueError(f"unsupported manifest dtype: {value}")
    return dtype


def _session_dtype(node):
    import numpy as np

    types = {
        "tensor(float16)": np.dtype("float16"),
        "tensor(float)": np.dtype("float32"),
        "tensor(double)": np.dtype("float64"),
        "tensor(int64)": np.dtype("int64"),
        "tensor(int32)": np.dtype("int32"),
    }
    try:
        return types[node.type]
    except KeyError as exc:
        raise ValueError(f"unsupported ONNX tensor type for {node.name}: {node.type}") from exc


def _node_map(nodes):
    return {node.name: node for node in nodes}


def _require_nodes(session, inputs, outputs, label):
    actual_inputs = _node_map(session.get_inputs())
    actual_outputs = _node_map(session.get_outputs())
    if set(actual_inputs) != set(inputs):
        raise ValueError(
            f"{label} inputs differ from supported fixed-context export: "
            f"expected {sorted(inputs)}, got {sorted(actual_inputs)}"
        )
    if set(actual_outputs) != set(outputs):
        raise ValueError(
            f"{label} outputs differ from supported fixed-context export: "
            f"expected {sorted(outputs)}, got {sorted(actual_outputs)}"
        )
    return actual_inputs, actual_outputs


def _mel_filterbank():
    """Torchaudio's HTK, unnormalized triangular mel bank for v4."""
    import numpy as np

    def hz_to_mel(hz):
        return np.float32(2595.0) * np.log10(np.float32(1.0) + np.asarray(hz, dtype=np.float32) / np.float32(700.0))

    def mel_to_hz(mel):
        return np.float32(700.0) * (
            np.power(np.float32(10.0), np.asarray(mel, dtype=np.float32) / np.float32(2595.0)) - np.float32(1.0)
        )

    frequencies = np.linspace(0.0, _SAMPLE_RATE / 2, _N_FFT // 2 + 1, dtype=np.float32)
    mel_points = np.linspace(hz_to_mel(0.0), hz_to_mel(_SAMPLE_RATE / 2), _N_MELS + 2, dtype=np.float32)
    hz_points = mel_to_hz(mel_points)
    widths = hz_points[1:] - hz_points[:-1]
    slopes = hz_points[None, :] - frequencies[:, None]
    down = -slopes[:, :-2] / widths[:-1][None, :]
    up = slopes[:, 2:] / widths[1:][None, :]
    return np.maximum(np.minimum(down, up), np.float32(0.0)).T.copy()


class Model:
    """Load one fixed-context GigaAM v4 RNN-T export from a local directory."""

    def __init__(self, manifest: Path):
        manifest_input = Path(manifest).expanduser()
        self.directory = manifest_input.parent.resolve(strict=True)
        self.manifest_path = manifest_input.resolve(strict=True)
        if not self.manifest_path.is_file():
            raise ValueError("streaming manifest must be a regular file")
        try:
            self.manifest_path.relative_to(self.directory)
        except ValueError as exc:
            raise ValueError("manifest must be inside the export directory") from exc
        self.manifest = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        self._validate_manifest()
        self._load_lock = threading.Lock()
        self._sessions = None
        self._tokenizer = None
        self._mel = _mel_filterbank()
        self._window = __import__("numpy").hanning(_N_FFT + 1)[:-1].astype("float32")

    def _validate_manifest(self):
        manifest = self.manifest
        name = manifest.get("model_name")
        context = manifest.get("future_context_ms")
        if (
            not isinstance(name, str)
            or not name.startswith("v4_rnnt_")
            or name.endswith("_dynamic")
            or type(context) is not int
            or context not in _CONTEXTS_MS
            or name != f"v4_rnnt_{context}ms"
        ):
            raise ValueError("only fixed-context GigaAM v4 RNN-T streaming exports are supported")
        if manifest.get("batched"):
            raise ValueError("batched/TRITON streaming exports are not supported")
        expected = {
            "subsampling_factor": _SUBSAMPLING,
            "frame_shift_ms": 40,
            "encoder_dim": _ENCODER_DIM,
        }
        for key, value in expected.items():
            if manifest.get(key) != value:
                raise ValueError(f"unsupported GigaAM streaming manifest {key}")
        if "context_frames" in manifest:
            raise ValueError("dynamic-context exports are not supported")
        for section in ("frontend", "step"):
            spec = manifest.get(section)
            if not isinstance(spec, dict) or not isinstance(spec.get("file"), str):
                raise ValueError(f"streaming manifest is missing {section}.file")
            self._path(spec["file"])
        for section in ("frontend", "step"):
            states = manifest[section].get("states", []) if section == "frontend" else manifest.get("states", [])
            if not isinstance(states, list):
                raise ValueError(f"invalid {section} state schema")
            for state in states:
                if (
                    not isinstance(state, dict)
                    or not isinstance(state.get("shape"), list)
                    or any(type(dim) is not int or dim < 0 for dim in state["shape"])
                ):
                    raise ValueError(f"invalid {section} state shape")
                _np_dtype(state.get("dtype", ""))
        prefix = manifest["model_name"]
        self._files = {
            "frontend": self._path(manifest["frontend"]["file"]),
            "step": self._path(manifest["step"]["file"]),
            "decoder": self._path(f"{prefix}_e2e_decoder.onnx"),
            "joint": self._path(f"{prefix}_e2e_joint.onnx"),
            "tokenizer": self._path(f"{prefix}_e2e_tokenizer.model"),
        }

    def _path(self, value: str) -> Path:
        candidate = Path(value)
        if candidate.is_absolute():
            raise ValueError("absolute model paths are not allowed")
        return _inside(self.directory, self.directory / candidate)

    def _load(self):
        if self._sessions is not None:
            return
        with self._load_lock:
            if self._sessions is not None:
                return
            import onnxruntime as ort
            import sentencepiece

            options = ort.SessionOptions()
            options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
            sessions = {
                name: ort.InferenceSession(str(path), sess_options=options, providers=["CPUExecutionProvider"])
                for name, path in self._files.items()
                if name != "tokenizer"
            }
            front_count = len(self.manifest["frontend"].get("states", []))
            cache_count = len(self.manifest.get("states", []))
            self._front_in, self._front_out = _require_nodes(
                sessions["frontend"],
                {"features", "feature_lengths", *(f"front_{i}" for i in range(front_count))},
                {"pre_encoded", "encoded_lengths", *(f"next_front_{i}" for i in range(front_count))},
                "frontend",
            )
            self._step_in, self._step_out = _require_nodes(
                sessions["step"],
                {"features", "feature_lengths", "position", "cache_valid", *(f"cache_{i}" for i in range(cache_count))},
                {
                    "encoded",
                    "encoded_lengths",
                    "next_position",
                    "next_cache_valid",
                    *(f"next_cache_{i}" for i in range(cache_count)),
                },
                "encoder step",
            )
            self._decoder_in, self._decoder_out = _require_nodes(
                sessions["decoder"], {"x", "hi", "ci"}, {"dec", "ho", "co"}, "e2e decoder"
            )
            self._joint_in, self._joint_out = _require_nodes(sessions["joint"], {"enc", "dec"}, {"joint"}, "e2e joint")
            self._validate_graph_types()
            tokenizer = sentencepiece.SentencePieceProcessor()
            if not tokenizer.load(str(self._files["tokenizer"])):
                raise ValueError("failed to load e2e SentencePiece tokenizer")
            if tokenizer.get_piece_size() != _VOCAB_SIZE:
                raise ValueError("e2e SentencePiece vocabulary does not match v4 RNNT")
            self._tokenizer = tokenizer
            self._sessions = sessions

    def _validate_graph_types(self):
        import numpy as np

        for mapping in (self._front_in, self._front_out, self._step_in, self._step_out):
            for node in mapping.values():
                _session_dtype(node)
        if _session_dtype(self._front_in["features"]) != np.dtype("float32"):
            raise ValueError("v4 streaming frontend must accept float32 log-mel features")
        for name in ("feature_lengths",):
            if _session_dtype(self._front_in[name]) != np.dtype("int64"):
                raise ValueError(f"unsupported frontend integer input: {name}")
        if _session_dtype(self._step_in["feature_lengths"]) != np.dtype("int64"):
            raise ValueError("encoder step feature_lengths must be int64")
        for name in ("position", "cache_valid"):
            if _session_dtype(self._step_in[name]) != np.dtype("int64"):
                raise ValueError(f"encoder step {name} must be int64")
        if _session_dtype(self._decoder_in["x"]) != np.dtype("int64"):
            raise ValueError("e2e decoder token input must be int64")
        for name in ("hi", "ci"):
            _session_dtype(self._decoder_in[name])
        for name in ("enc", "dec"):
            _session_dtype(self._joint_in[name])
        if _session_dtype(self._joint_out["joint"]) not in (
            np.dtype("float16"),
            np.dtype("float32"),
            np.dtype("float64"),
        ):
            raise ValueError("unsupported e2e joint output dtype")
        for section, nodes, prefix in (
            ("frontend", self._front_out, "next_front_"),
            ("step", self._step_out, "next_cache_"),
        ):
            specs = (
                self.manifest["frontend"].get("states", [])
                if section == "frontend"
                else self.manifest.get("states", [])
            )
            for index, spec in enumerate(specs):
                node = nodes[f"{prefix}{index}"]
                if _session_dtype(node) != _np_dtype(spec["dtype"]):
                    raise ValueError(f"{section} cache dtype disagrees with manifest")

    def new_utterance(self):
        self._load()
        return _Utterance(self)


class _Utterance:
    def __init__(self, model: Model):
        import numpy as np

        self.model = model
        manifest = model.manifest
        # Official exports serialize the validated frame shift as 40.0.
        self.chunk_frames = int(manifest["future_context_ms"] // manifest["frame_shift_ms"])
        self.mel_packet = _SUBSAMPLING * self.chunk_frames
        self.front_cache = [
            np.zeros(spec["shape"], dtype=_np_dtype(spec["dtype"])) for spec in manifest["frontend"].get("states", [])
        ]
        self.encoder_cache = [
            np.zeros(spec["shape"], dtype=_np_dtype(spec["dtype"])) for spec in manifest.get("states", [])
        ]
        self.position = 0
        self.cache_valid = 0
        self.audio_pending = np.empty(0, dtype=np.float32)
        self.features_pending = np.empty((1, _N_MELS, 0), dtype=np.float32)
        self.tokens: list[int] = []
        self.previous = None
        self.hidden = None
        self.prediction = None
        self.prediction_hidden = None
        self.closed = False

    def feed(self, samples, *, final: bool = False) -> str:
        import numpy as np

        if self.closed:
            raise RuntimeError("GigaAM utterance is closed")
        if not isinstance(final, bool):
            raise TypeError("final must be bool")
        audio = np.asarray(samples)
        if audio.dtype != np.dtype("float32") or audio.ndim != 1:
            raise TypeError("samples must be a one-dimensional float32 array at 16 kHz")
        if not np.isfinite(audio).all():
            raise ValueError("samples contain non-finite values")
        if audio.size:
            self.audio_pending = np.concatenate((self.audio_pending, audio))
            self.features_pending = np.concatenate((self.features_pending, self._extract_features()), axis=2)
        ready = self.features_pending.shape[2] // self.mel_packet * self.mel_packet
        if final:
            ready = self.features_pending.shape[2]
        if ready:
            mel = self.features_pending[:, :, :ready]
            self.features_pending = self.features_pending[:, :, ready:].copy()
            self._encode_and_decode(mel, ready)
        if final:
            self.closed = True
        text = self.model._tokenizer.decode(self.tokens)
        return text if final else text.rstrip("\ufffd")

    def _extract_features(self):
        import numpy as np

        frames = max(0, (self.audio_pending.size - _N_FFT) // _HOP + 1)
        if not frames:
            return np.empty((1, _N_MELS, 0), dtype=np.float32)
        count = (frames - 1) * _HOP + _N_FFT
        windows = np.lib.stride_tricks.sliding_window_view(self.audio_pending[:count], _N_FFT)[::_HOP]
        spectrum = np.fft.rfft(windows * self.model._window[None, :], n=_N_FFT, axis=1)
        power = (spectrum.real * spectrum.real + spectrum.imag * spectrum.imag).astype(np.float32)
        mel = self.model._mel @ power.T
        features = np.log(np.clip(mel, np.float32(1e-9), np.float32(1e9))).astype(np.float32)
        self.audio_pending = self.audio_pending[frames * _HOP :].copy()
        return features[None, :, :]

    def _run(self, session, input_map, values):
        feeds = {}
        for name, value in values.items():
            node = input_map[name]
            array = value if hasattr(value, "dtype") else __import__("numpy").asarray(value)
            if array.dtype != _session_dtype(node):
                array = array.astype(_session_dtype(node), copy=False)
            feeds[name] = __import__("numpy").ascontiguousarray(array)
        return session.run(None, feeds)

    def _encode_and_decode(self, mel, valid_mel_frames):
        import numpy as np

        # Exported frontend/step graphs have a fixed time dimension equal to
        # one context packet. Split long client chunks into packets and pad only
        # the final short packet while retaining its true feature length.
        for start in range(0, mel.shape[2], self.mel_packet):
            valid = min(self.mel_packet, valid_mel_frames - start)
            packet = mel[:, :, start : start + valid]
            if valid < self.mel_packet:
                packet = np.pad(packet, ((0, 0), (0, 0), (0, self.mel_packet - valid)))
            self._encode_packet(packet, valid)

    def _encode_packet(self, mel, valid_mel_frames):
        import numpy as np

        sessions = self.model._sessions
        front_values = {
            "features": mel,
            "feature_lengths": np.asarray([valid_mel_frames], dtype=np.int64),
        }
        front_values.update({f"front_{i}": cache for i, cache in enumerate(self.front_cache)})
        front_result = self._run(sessions["frontend"], self.model._front_in, front_values)
        front_out = dict(zip((node.name for node in sessions["frontend"].get_outputs()), front_result))
        features = front_out["pre_encoded"]
        feature_lengths = front_out["encoded_lengths"].astype(np.int64, copy=False)
        self.front_cache = [front_out[f"next_front_{i}"].copy() for i in range(len(self.front_cache))]
        step_values = {
            "features": features,
            "feature_lengths": feature_lengths,
            "position": np.asarray([self.position], dtype=np.int64),
            "cache_valid": np.asarray([self.cache_valid], dtype=np.int64),
        }
        step_values.update({f"cache_{i}": cache for i, cache in enumerate(self.encoder_cache)})
        step_result = self._run(sessions["step"], self.model._step_in, step_values)
        step_out = dict(zip((node.name for node in sessions["step"].get_outputs()), step_result))
        encoded = step_out["encoded"]
        valid_encoded = int(np.asarray(step_out["encoded_lengths"]).reshape(-1)[0])
        self.position = int(np.asarray(step_out["next_position"]).reshape(-1)[0])
        self.cache_valid = int(np.asarray(step_out["next_cache_valid"]).reshape(-1)[0])
        self.encoder_cache = [step_out[f"next_cache_{i}"].copy() for i in range(len(self.encoder_cache))]
        for frame in range(min(valid_encoded, encoded.shape[2])):
            self._decode_frame(encoded[:, :, frame : frame + 1])

    def _decode_frame(self, encoder_frame):
        import numpy as np

        sessions = self.model._sessions
        for _ in range(_MAX_SYMBOLS):
            if self.prediction is None:
                token = _BLANK if self.previous is None else self.previous
                if self.hidden is None:
                    float_dtype = _session_dtype(self.model._decoder_in["hi"])
                    state_shape = (_PRED_LAYERS, 1, _PRED_HIDDEN)
                    hidden = np.zeros(state_shape, dtype=float_dtype)
                    cell = np.zeros(state_shape, dtype=_session_dtype(self.model._decoder_in["ci"]))
                else:
                    hidden, cell = self.hidden
                values = {
                    "x": np.asarray([[token]], dtype=np.int64),
                    "hi": hidden,
                    "ci": cell,
                }
                result = self._run(sessions["decoder"], self.model._decoder_in, values)
                outputs = dict(zip((node.name for node in sessions["decoder"].get_outputs()), result))
                self.prediction = outputs["dec"]
                self.prediction_hidden = (outputs["ho"], outputs["co"])
            joint_values = {
                "enc": encoder_frame,
                "dec": self.prediction.transpose(0, 2, 1),
            }
            result = self._run(sessions["joint"], self.model._joint_in, joint_values)
            logits = dict(zip((node.name for node in sessions["joint"].get_outputs()), result))["joint"]
            label = int(np.asarray(logits).reshape(-1, logits.shape[-1])[0].argmax())
            if label == _BLANK:
                return
            self.tokens.append(label)
            self.previous = label
            self.hidden = self.prediction_hidden
            self.prediction = None
            self.prediction_hidden = None
