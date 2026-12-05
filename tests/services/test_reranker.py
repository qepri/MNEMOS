"""Reranker loading contract (feature 011, US1).

No model is ever downloaded: `sentence_transformers.CrossEncoder` is replaced
with a stub that records how it was constructed. What matters here is what we
*ask* the library for - an explicit sigmoid (the Qwen3-Reranker saved config
declares an Identity activation, so raw log-odds would saturate the [0, 1]
clamp in rag.py), `dtype` rather than the deprecated `torch_dtype`, and a
model cache that follows `settings.RERANKER_MODEL`.
"""
import numpy as np
import pytest
import torch

pytestmark = pytest.mark.service


class _StubCrossEncoder:
    instances = []
    fail_ids = set()

    def __init__(self, model_name, **kwargs):
        if model_name in self.fail_ids:
            raise OSError(f"cannot load {model_name}")
        self.model_name = model_name
        self.kwargs = kwargs
        _StubCrossEncoder.instances.append(self)

    def predict(self, pairs, show_progress_bar=False):
        # Sigmoid-range scores, as the real model returns with activation_fn=Sigmoid.
        return np.linspace(0.9, 0.1, num=len(pairs))


@pytest.fixture
def stub_cross_encoder(monkeypatch):
    import sentence_transformers
    from config.settings import settings
    from app.services import reranker

    _StubCrossEncoder.instances = []
    _StubCrossEncoder.fail_ids = set()
    monkeypatch.setattr(sentence_transformers, "CrossEncoder", _StubCrossEncoder)
    monkeypatch.setattr(settings, "RERANKER_ENABLED", "true")
    monkeypatch.setattr(settings, "RERANKER_MODEL", "stub/good")
    reranker.reset()
    yield _StubCrossEncoder
    reranker.reset()


def _device(monkeypatch, device):
    from app.utils.hardware import HardwareDetector
    monkeypatch.setattr(HardwareDetector, "resolve_device", staticmethod(lambda requested=None: device))


def test_cuda_load_passes_sigmoid_and_dtype(stub_cross_encoder, monkeypatch):
    from config.settings import settings
    from app.services import reranker

    _device(monkeypatch, "cuda")
    monkeypatch.setattr(settings, "EMBEDDING_USE_FP16", True)

    assert reranker.rerank("q", ["a", "b"]) is not None
    kwargs = stub_cross_encoder.instances[-1].kwargs

    assert isinstance(kwargs["activation_fn"], torch.nn.Sigmoid)
    assert kwargs["model_kwargs"] == {"dtype": torch.float16}
    assert "torch_dtype" not in kwargs["model_kwargs"]
    assert kwargs["device"] == "cuda"


def test_cpu_load_still_passes_sigmoid(stub_cross_encoder, monkeypatch):
    from app.services import reranker

    _device(monkeypatch, "cpu")

    assert reranker.rerank("q", ["a"]) is not None
    kwargs = stub_cross_encoder.instances[-1].kwargs

    assert isinstance(kwargs["activation_fn"], torch.nn.Sigmoid)
    assert kwargs["model_kwargs"] == {}


def test_changing_model_setting_reloads(stub_cross_encoder, monkeypatch):
    from config.settings import settings
    from app.services import reranker

    _device(monkeypatch, "cpu")
    reranker.rerank("q", ["a"])
    monkeypatch.setattr(settings, "RERANKER_MODEL", "stub/other")
    reranker.rerank("q", ["a"])

    assert [m.model_name for m in stub_cross_encoder.instances] == ["stub/good", "stub/other"]
    assert reranker.active_model() == "stub/other"


def test_load_failure_is_cached_per_model(stub_cross_encoder, monkeypatch):
    from config.settings import settings
    from app.services import reranker

    # Count warnings at the logger itself: app/logging_config.py removes every
    # root handler (including pytest's caplog handler) when the app is created.
    warnings = []
    monkeypatch.setattr(reranker.logger, "warning", lambda msg, *a, **k: warnings.append(str(msg)))

    _device(monkeypatch, "cpu")
    stub_cross_encoder.fail_ids = {"bad/model"}
    monkeypatch.setattr(settings, "RERANKER_MODEL", "bad/model")

    assert reranker.rerank("q", ["a"]) is None
    assert reranker.rerank("q", ["a"]) is None
    assert sum("Reranker unavailable" in w for w in warnings) == 1
    assert reranker.active_model() == "unavailable:bad/model"

    # A different, working model is not poisoned by the earlier failure.
    monkeypatch.setattr(settings, "RERANKER_MODEL", "stub/good")
    assert reranker.rerank("q", ["a"]) is not None
    assert reranker.active_model() == "stub/good"


def test_active_model_none_when_disabled(stub_cross_encoder, monkeypatch):
    from config.settings import settings
    from app.services import reranker

    monkeypatch.setattr(settings, "RERANKER_ENABLED", "false")
    assert reranker.active_model() == "none"
    assert reranker.rerank("q", ["a"]) is None


def test_scores_are_floats_in_unit_range(stub_cross_encoder, monkeypatch):
    from app.services import reranker

    _device(monkeypatch, "cpu")
    scores = reranker.rerank("q", ["a", "b", "c"])

    assert isinstance(scores, list)
    assert all(type(s) is float and 0.0 <= s <= 1.0 for s in scores)


def test_reset_clears_model_and_failures(stub_cross_encoder, monkeypatch):
    from config.settings import settings
    from app.services import reranker

    _device(monkeypatch, "cpu")
    stub_cross_encoder.fail_ids = {"bad/model"}
    monkeypatch.setattr(settings, "RERANKER_MODEL", "bad/model")
    reranker.rerank("q", ["a"])
    reranker.reset()

    stub_cross_encoder.fail_ids = set()
    assert reranker.rerank("q", ["a"]) is not None  # retried after reset
    assert reranker.active_model() == "bad/model"


def test_sigmoid_is_computed_in_fp32():
    # predict() applies the activation before casting, so fp16 sigmoid would
    # round every confident logit to the same value and erase the top order.
    from app.services.reranker import _sigmoid_module

    out = _sigmoid_module()(torch.tensor([7.6, 8.0, 9.0], dtype=torch.float16))
    assert out.dtype == torch.float32
    assert out[0] < out[1] < out[2]


def test_inference_failure_marks_run_degraded(stub_cross_encoder, monkeypatch):
    from app.services import reranker

    _device(monkeypatch, "cpu")
    assert reranker.rerank("q", ["a"]) is not None

    def boom(self, pairs, show_progress_bar=False):
        raise RuntimeError("CUDA out of memory")

    monkeypatch.setattr(_StubCrossEncoder, "predict", boom)
    assert reranker.rerank("q", ["a"]) is None
    assert reranker.active_model() == "degraded:stub/good"

    reranker.reset()
    assert reranker.active_model() == "stub/good"


def test_non_finite_scores_fall_back_to_fused(stub_cross_encoder, monkeypatch):
    from app.services import reranker

    _device(monkeypatch, "cpu")
    monkeypatch.setattr(_StubCrossEncoder, "predict",
                        lambda self, pairs, show_progress_bar=False: np.array([0.5, float("nan")]))
    assert reranker.rerank("q", ["a", "b"]) is None
    assert reranker.active_model() == "degraded:stub/good"
