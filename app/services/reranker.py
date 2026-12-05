"""Cross-encoder reranking of fused retrieval candidates.

A bi-encoder (the embedding model) scores query and passage independently; a
cross-encoder reads them together and is markedly better at deciding which
passage actually answers the question. It is too slow to run over the whole
library, so it only reorders the top fused candidates.

Supported models: classic sequence-classification cross-encoders
(``BAAI/bge-reranker-v2-m3``, the default) and causal-LM rerankers such as
``Qwen/Qwen3-Reranker-0.6B``, which sentence-transformers loads with a yes/no
logit head and the model's own prompt template.

Reranking is an enhancement, never a dependency: if the model is disabled,
cannot be downloaded, or fails at inference, `rerank` returns None and the
caller keeps the fused order. A load failure is remembered per model id, so a
missing model costs one log line, not one failed download per query - and a
failed id never hides a different, working one.
"""
import gc
import logging
import math
import threading
from typing import List, Optional, Set

from config.settings import settings

logger = logging.getLogger(__name__)

_lock = threading.Lock()
_model = None
_model_name: Optional[str] = None
_failed: Set[str] = set()
# Ids that loaded but failed while scoring: results fell back to fused order.
_degraded: Set[str] = set()


def _sigmoid_module():
    import torch

    class _Fp32Sigmoid(torch.nn.Sigmoid):
        # predict() applies the activation before casting to float, so under
        # fp16 every confident logit (>= ~8) rounds to exactly 1.0 and the
        # reranker's top hits tie. Computing the sigmoid in fp32 keeps them apart.
        def forward(self, x):
            return torch.sigmoid(x.float())

    return _Fp32Sigmoid()


def _release_gpu_memory():
    # A CrossEncoder sits in a reference cycle (its model card points back at
    # it), so dropping the reference frees nothing until the cycle collector
    # runs. Collect first, or empty_cache() cannot release its weights.
    gc.collect()
    try:
        import torch
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
    except Exception:
        pass


def is_enabled() -> bool:
    mode = str(settings.RERANKER_ENABLED).strip().lower()
    if mode in ("true", "1", "yes", "on"):
        return True
    if mode in ("false", "0", "no", "off", ""):
        return False
    # auto: only where it is cheap - local embeddings on a GPU.
    if settings.EMBEDDING_PROVIDER != "local":
        return False
    try:
        from app.utils.hardware import HardwareDetector
        return HardwareDetector.resolve_device(settings.EMBEDDING_DEVICE) == "cuda"
    except Exception:
        return False


def _load():
    global _model, _model_name
    wanted = settings.RERANKER_MODEL
    with _lock:
        if _model is not None and _model_name == wanted:
            return _model
        if wanted in _failed:
            return None
        if _model is not None:
            _model, _model_name = None, None
            _release_gpu_memory()
        try:
            import torch
            from sentence_transformers import CrossEncoder
            from app.utils.hardware import HardwareDetector

            device = HardwareDetector.resolve_device(settings.EMBEDDING_DEVICE)
            model_kwargs = {}
            if device == "cuda" and settings.EMBEDDING_USE_FP16:
                # Shares the GPU with llama.cpp: fp16 halves its VRAM.
                model_kwargs["dtype"] = torch.float16
            logger.info(f"Loading reranker {wanted} on {device}")
            # The sigmoid must be explicit (011 research R-3): Qwen3-Reranker's
            # saved config declares an Identity activation, so it would return
            # raw log-odds that saturate the [0, 1] clamp in rag.py. For
            # bge-style models (num_labels == 1) sigmoid is already the default.
            _model = CrossEncoder(wanted, device=device, max_length=512,
                                  activation_fn=_sigmoid_module(),
                                  model_kwargs=model_kwargs)
            _model_name = wanted
        except Exception as e:
            _failed.add(wanted)
            logger.warning(f"Reranker unavailable, using fused ranking instead: {e}")
        return _model


def rerank(query: str, passages: List[str]) -> Optional[List[float]]:
    """Relevance score per passage in [0, 1] (higher is better), or None to
    keep the caller's order."""
    if not passages or not is_enabled():
        return None
    model = _load()
    if model is None:
        return None
    try:
        scores = [float(s) for s in model.predict([(query, p) for p in passages],
                                                  show_progress_bar=False)]
    except Exception as e:
        _degraded.add(settings.RERANKER_MODEL)
        logger.warning(f"Reranking failed, using fused ranking instead: {e}")
        return None
    if not all(math.isfinite(s) for s in scores):
        # rag.py clamps to [0, 1]; a NaN would clamp to 1.0 for every candidate.
        _degraded.add(settings.RERANKER_MODEL)
        logger.warning("Reranker returned non-finite scores, using fused ranking instead")
        return None
    return scores


def active_model() -> str:
    """Which reranker scores results right now: the model id, "none" when
    reranking is disabled, "unavailable:<id>" after that id failed to load, or
    "degraded:<id>" after it failed while scoring (some results fell back to
    fused order). Used to label evaluation reports."""
    if not is_enabled():
        return "none"
    wanted = settings.RERANKER_MODEL
    if wanted in _failed:
        return f"unavailable:{wanted}"
    if wanted in _degraded:
        return f"degraded:{wanted}"
    return wanted


def reset() -> None:
    """Forget the loaded model and any cached failures (tests, settings changes)."""
    global _model, _model_name
    with _lock:
        had_model = _model is not None
        _model = None
        _model_name = None
        _failed.clear()
        _degraded.clear()
    if had_model:
        _release_gpu_memory()
