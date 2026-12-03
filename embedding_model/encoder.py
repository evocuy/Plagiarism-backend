from __future__ import annotations

import hashlib
from collections.abc import Sequence
from pathlib import Path
from tempfile import NamedTemporaryFile

import numpy as np
from scipy.sparse import csr_matrix, hstack
from sklearn.feature_extraction.text import HashingVectorizer


FORMAT_VERSION = 1
DIMENSIONS = 128
FEATURE_BUCKETS = 2**14
PROJECTION_SHAPE = (2 * FEATURE_BUCKETS, DIMENSIONS)
ARTIFACTS = Path(__file__).resolve().parent / "artifacts"

_WORDS = HashingVectorizer(
    n_features=FEATURE_BUCKETS, ngram_range=(1, 2), dtype=np.float32,
    token_pattern=r"(?u)\b\w+\b",
)
_SUBWORDS = HashingVectorizer(
    n_features=FEATURE_BUCKETS, analyzer="char_wb", ngram_range=(3, 5), dtype=np.float32,
)


def sentence_features(sentences: Sequence[str]) -> csr_matrix:
    return hstack((_WORDS.transform(sentences), _SUBWORDS.transform(sentences)), format="csr")


def normalize_rows(values: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    norms = np.linalg.norm(values, axis=1, keepdims=True)
    np.maximum(norms, 1e-8, out=norms)
    return values / norms, norms


def _model_id(stream) -> str:
    return "skripsi-id-" + hashlib.file_digest(stream, "sha256").hexdigest()[:20]


class SentenceEncoder:
    def __init__(self, model_id: str, projection: np.ndarray):
        self.model_id = model_id
        self.projection = projection

    @classmethod
    def load(cls, path: Path) -> SentenceEncoder:
        with path.open("rb") as stream:
            model_id = _model_id(stream)
            stream.seek(0)
            with np.load(stream, allow_pickle=False) as checkpoint:
                if checkpoint["version"].item() != FORMAT_VERSION:
                    raise ValueError("Versi checkpoint embedding tidak didukung.")
                projection = checkpoint["projection"]
        if (projection.shape != PROJECTION_SHAPE or projection.dtype != np.float32
                or not np.isfinite(projection).all()):
            raise ValueError("Bobot checkpoint embedding tidak valid.")
        projection.flags.writeable = False
        return cls(model_id, projection)

    def encode(self, sentences: Sequence[str]) -> np.ndarray:
        if not len(sentences):
            return np.empty((0, DIMENSIONS), dtype=np.float32)
        vectors, _ = normalize_rows(sentence_features(sentences) @ self.projection)
        return vectors


def save_checkpoint(projection: np.ndarray, output_dir: Path) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w+b", dir=output_dir, suffix=".npz", delete=False) as stream:
        temporary = Path(stream.name)
    try:
        with temporary.open("w+b") as stream:
            np.savez_compressed(stream, version=FORMAT_VERSION, projection=projection)
            stream.seek(0)
            destination = output_dir / f"{_model_id(stream)}.npz"
        temporary.replace(destination)
        return destination
    finally:
        temporary.unlink(missing_ok=True)
