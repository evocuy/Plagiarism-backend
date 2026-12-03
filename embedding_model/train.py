"""Train an Indonesian sentence encoder from randomly initialized weights."""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import defaultdict
from collections.abc import Iterable
from itertools import product
from pathlib import Path
from urllib.request import urlopen

import numpy as np
from scipy.sparse import csr_matrix
from scipy.special import expit
from sklearn.metrics import roc_auc_score
from threadpoolctl import threadpool_limits

from app.services.preprocessing_service import PreprocessingService
from app.services.tfidf_service import TfidfService
from embedding_model.encoder import (
    ARTIFACTS, DIMENSIONS, PROJECTION_SHAPE, normalize_rows, save_checkpoint, sentence_features,
)


Triplet = tuple[str, str, str]
DATA = Path(__file__).resolve().parent / "data"
INDONLI_REVISION = "7b55d8217cc8417a8268b2ee6ba07bbfb75a4c8b"
INDONLI_URL = f"https://raw.githubusercontent.com/ir-nlp-csui/indonli/{INDONLI_REVISION}/data/indonli"
INDONLI_CHECKSUMS = {
    "train": "c18a2974a8683d283d0c8eb3d944354d3c5ce54ab6232613d932c0bd2a82abf8",
    "val": "56a553253453bb710fde569b72b0c78a2bc52898ed6eb92b7b6d695f42ed18f1",
    "test_expert": "70a798b476c0753c36b7f8cb0b15b69797f5679cc50988089699c47f718e01b1",
}


def indonli_triplets(split: str, cache: Path) -> Iterable[Triplet]:
    path = cache / f"indonli-{split}.jsonl"
    expected = INDONLI_CHECKSUMS[split]
    data = path.read_bytes() if path.is_file() else b""
    if hashlib.sha256(data).hexdigest() != expected:
        with urlopen(f"{INDONLI_URL}/{split}.jsonl", timeout=45) as response:
            data = response.read()
        if hashlib.sha256(data).hexdigest() != expected:
            raise ValueError(f"Checksum IndoNLI {split} berbeda dari rilis yang dipakai.")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    by_premise = defaultdict(lambda: defaultdict(set))
    for line in data.splitlines():
        row = json.loads(line)
        by_premise[row["premise"]][row["label"]].add(row["hypothesis"])
    for premise, hypotheses in by_premise.items():
        positives = sorted(hypotheses["e"])
        negatives = sorted((hypotheses["c"] | hypotheses["n"]) - hypotheses["e"])
        for positive, negative in product(positives, negatives):
            yield premise, positive, negative


def read_triplets(path: Path) -> Iterable[Triplet]:
    with path.open(encoding="utf-8") as stream:
        for line_number, line in enumerate(stream, start=1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
                triplet = (row["anchor"], row["positive"], row["negative"])
                if not all(isinstance(text, str) and text.strip() for text in triplet):
                    raise ValueError("Kalimat wajib berupa teks.")
            except (KeyError, TypeError, ValueError) as error:
                raise ValueError(f"Triplet tidak valid di {path.name} baris {line_number}.") from error
            yield triplet


def prepare_triplets(rows: Iterable[Triplet], preprocessor: PreprocessingService) -> list[Triplet]:
    cleaned = {}
    for anchor, positive, negative in rows:
        triplet = (preprocessor.clean_text(anchor), preprocessor.clean_text(positive),
                   preprocessor.clean_text(negative))
        if all(triplet) and triplet[2] not in triplet[:2]:
            cleaned[triplet] = None
    return list(cleaned)


def triplet_features(triplets: list[Triplet]) -> csr_matrix:
    return sentence_features([text for triplet in triplets for text in triplet])


def _update_projection(features: csr_matrix, weights: np.ndarray, accumulated: np.ndarray) -> float:
    # Compact to features present in this batch so Adagrad only updates touched rows.
    columns, indices = np.unique(features.indices, return_inverse=True)
    compact = csr_matrix((features.data, indices, features.indptr), shape=(features.shape[0], len(columns)))
    unit, norms = normalize_rows(compact @ weights[columns])
    anchor, positive, negative = unit.reshape(-1, 3, DIMENSIONS).transpose(1, 0, 2)

    # Penalize batches where the cosine gap between true and false matches is small.
    temperature = 0.2
    gap = np.sum(anchor * (positive - negative), axis=1, keepdims=True)
    scaled_error = (0.25 - gap) / temperature
    factor = expit(scaled_error) / (len(anchor) * temperature)
    direction = np.stack((factor * (negative - positive), -factor * anchor, factor * anchor), axis=1)
    direction = direction.reshape(-1, DIMENSIONS)
    # Differentiate L2 normalization before backpropagating through the projection.
    raw_gradient = (direction - unit * np.sum(direction * unit, axis=1, keepdims=True)) / norms
    gradient = compact.T @ raw_gradient
    accumulated[columns] += gradient * gradient
    weights[columns] -= 0.02 * gradient / np.sqrt(accumulated[columns])
    return float(np.logaddexp(0, scaled_error).mean())


def _cosine_pairs(features: csr_matrix, projection: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    unit, _ = normalize_rows(features @ projection)
    anchor, positive, negative = unit.reshape(-1, 3, DIMENSIONS).transpose(1, 0, 2)
    return (np.sum(anchor * positive, axis=1).clip(-1, 1),
            np.sum(anchor * negative, axis=1).clip(-1, 1))


def _metrics(positive: np.ndarray, negative: np.ndarray) -> dict:
    return {
        "triplets": len(positive),
        "ranked_correctly": int((positive > negative + 1e-6).sum()),
        "mean_positive_cosine": float(positive.mean()),
        "mean_negative_cosine": float(negative.mean()),
        "pair_roc_auc": float(roc_auc_score(
            np.concatenate((np.ones(len(positive)), np.zeros(len(negative)))),
            np.concatenate((positive, negative)),
        )),
    }


def train_projection(
    training: list[Triplet], validation: list[Triplet], *, epochs: int, seed: int,
) -> tuple[np.ndarray, int, dict]:
    train_features = triplet_features(training)
    validation_features = triplet_features(validation)
    rng = np.random.default_rng(seed)
    weights = rng.standard_normal(PROJECTION_SHAPE, dtype=np.float32) * np.float32(0.025)
    accumulated = np.full_like(weights, 0.0001)
    best_weights = weights.copy()
    best_epoch = 0
    best_metrics = _metrics(*_cosine_pairs(validation_features, weights))
    offsets = np.arange(3)

    with threadpool_limits(limits=2, user_api="blas"):
        for epoch in range(1, epochs + 1):
            shuffled = rng.permutation(len(training))
            losses = []
            for start in range(0, len(training), 64):
                batch = shuffled[start:start + 64]
                rows = (3 * batch[:, None] + offsets).ravel()
                losses.append(_update_projection(train_features[rows], weights, accumulated))

            metrics = _metrics(*_cosine_pairs(validation_features, weights))
            print(f"epoch={epoch} loss={np.mean(losses):.4f} val_auc={metrics['pair_roc_auc']:.4f}", flush=True)
            # The test sets are held until after checkpoint selection.
            if best_epoch == 0 or metrics["pair_roc_auc"] > best_metrics["pair_roc_auc"]:
                best_weights = weights.copy()
                best_epoch = epoch
                best_metrics = metrics
    return best_weights, best_epoch, best_metrics


def evaluate(triplets: list[Triplet], projection: np.ndarray) -> dict:
    positive, negative = _cosine_pairs(triplet_features(triplets), projection)
    tfidf = TfidfService()
    baseline = np.array([
        (tfidf.calculate_pair_similarity(anchor, match), tfidf.calculate_pair_similarity(anchor, nonmatch))
        for anchor, match, nonmatch in triplets
    ])
    return {"embedding": _metrics(positive, negative), "tf_idf": _metrics(*baseline.T)}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--epochs", type=int, default=16)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--output-dir", type=Path, default=ARTIFACTS)
    parser.add_argument("--train-triplets", type=Path, default=DATA / "academic_train.jsonl")
    parser.add_argument("--test-triplets", type=Path, default=DATA / "academic_test.jsonl")
    args = parser.parse_args()
    if args.epochs < 1:
        parser.error("--epochs minimal 1.")

    preprocessor = PreprocessingService()
    cache = args.output_dir / "data"
    public_training = prepare_triplets(indonli_triplets("train", cache), preprocessor)
    validation = prepare_triplets(indonli_triplets("val", cache), preprocessor)
    academic_training = prepare_triplets(read_triplets(args.train_triplets), preprocessor)
    academic_test = prepare_triplets(read_triplets(args.test_triplets), preprocessor)
    if not academic_training or not academic_test:
        parser.error("Data latihan dan uji akademik wajib punya triplet yang bisa dibandingkan.")

    training_anchors = {row[0] for row in public_training + academic_training}
    if any(row[0] in training_anchors for row in academic_test):
        parser.error("Kalimat acuan uji akademik harus berbeda dari latihan.")

    # Give the smaller in-domain set more influence without repeating the public corpus.
    training = public_training + academic_training * 12
    projection, epoch, validation_metrics = train_projection(training, validation, epochs=args.epochs, seed=args.seed)
    public_test = prepare_triplets(indonli_triplets("test_expert", cache), preprocessor)
    report = {
        "dimensions": DIMENSIONS,
        "seed": args.seed,
        "indonli_revision": INDONLI_REVISION,
        "public_training_triplets": len(public_training),
        "academic_training_triplets": len(academic_training),
        "epochs_run": args.epochs,
        "selected_epoch": epoch,
        "indonli_validation": validation_metrics,
        "indonli_expert_test": evaluate(public_test, projection),
        "academic_test": evaluate(academic_test, projection),
    }
    checkpoint = save_checkpoint(projection, args.output_dir)
    report["model"] = checkpoint.stem
    report_path = checkpoint.with_suffix(".json")
    report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"checkpoint": str(checkpoint), "report": str(report_path), "model": checkpoint.stem}))


if __name__ == "__main__":
    main()
