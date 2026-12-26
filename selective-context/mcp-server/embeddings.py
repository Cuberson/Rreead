"""Optional, offline-only semantic retrieval. Hooks never import the model."""

from __future__ import annotations

import math
import os
import struct

from util import env_bool, env_value


class LocalEmbeddingProvider:
    def __init__(self, model_name: str):
        self.model = model_name
        self._model = None

    def _load(self):
        if self._model is None:
            # Prevent accidental network calls even when a model name is supplied instead of a path.
            os.environ["HF_HUB_OFFLINE"] = "1"
            os.environ["TRANSFORMERS_OFFLINE"] = "1"
            from sentence_transformers import SentenceTransformer
            self._model = SentenceTransformer(self.model, device="cpu", local_files_only=True)
        return self._model

    def encode(self, texts: list[str]) -> list[list[float]]:
        model = self._load()
        vectors = model.encode(texts, normalize_embeddings=True, show_progress_bar=False, batch_size=16)
        return [list(map(float, vector)) for vector in vectors]


_CACHE: dict[str, LocalEmbeddingProvider] = {}


def get_provider(force: bool = False) -> tuple[LocalEmbeddingProvider | None, str]:
    if not force and not env_bool("SELECTIVE_CONTEXT_EMBEDDINGS", False):
        return None, "disabled"
    model = env_value("SELECTIVE_CONTEXT_EMBEDDING_MODEL")
    if not model:
        return None, "not_configured"
    try:
        import sentence_transformers  # noqa: F401
    except ImportError:
        return None, "dependency_missing"
    if model not in _CACHE:
        _CACHE[model] = LocalEmbeddingProvider(model)
    provider = _CACHE[model]
    try:
        provider._load()
    except Exception:
        return None, "model_unavailable_offline"
    return provider, "ready"


def pack_vector(vector: list[float]) -> bytes:
    if not vector:
        return b""
    return struct.pack("<" + "f" * len(vector), *vector)


def unpack_vector(blob: bytes) -> list[float]:
    if not blob or len(blob) % 4:
        return []
    return list(struct.unpack("<" + "f" * (len(blob) // 4), blob))


def cosine(left: list[float] | bytes, right: list[float] | bytes) -> float:
    left = unpack_vector(left) if isinstance(left, bytes) else left
    right = unpack_vector(right) if isinstance(right, bytes) else right
    if not left or len(left) != len(right):
        return 0.0
    dot = sum(a * b for a, b in zip(left, right))
    left_norm = math.sqrt(sum(a * a for a in left))
    right_norm = math.sqrt(sum(b * b for b in right))
    if not left_norm or not right_norm:
        return 0.0
    return dot / (left_norm * right_norm)
