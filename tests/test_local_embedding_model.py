import numpy as np

from embedding_model.encoder import DIMENSIONS, PROJECTION_SHAPE, SentenceEncoder, save_checkpoint
from embedding_model.train import train_projection


def test_training_learns_to_rank_a_paraphrase_above_a_hard_negative():
    triplet = (
        "tingkat kepuasan pengguna meningkat",
        "pelanggan merasa makin puas",
        "tingkat kepuasan pengguna menurun",
    )
    projection, epoch, metrics = train_projection([triplet] * 64, [triplet], epochs=6, seed=42)
    assert epoch > 0
    assert metrics["ranked_correctly"] == 1
    encoder = SentenceEncoder("test-model", projection)
    anchor, positive, negative = encoder.encode(list(triplet))
    assert anchor @ positive > anchor @ negative


def test_checkpoint_controls_the_model_version_and_preserves_batch_vectors(tmp_path):
    rng = np.random.default_rng(42)
    projection = rng.standard_normal(PROJECTION_SHAPE, dtype=np.float32)
    path = save_checkpoint(projection, tmp_path)
    encoder = SentenceEncoder.load(path)
    sentences = ["wawancara daring", "analisis data", "wawancara daring"]
    vectors = encoder.encode(sentences)

    assert encoder.model_id == path.stem
    assert vectors.shape == (3, DIMENSIONS)
    np.testing.assert_allclose(np.linalg.norm(vectors, axis=1), 1, atol=1e-6)
    np.testing.assert_array_equal(vectors[0], vectors[2])
    np.testing.assert_array_equal(vectors, SentenceEncoder(path.stem, projection).encode(sentences))
    assert not np.array_equal(vectors[0], vectors[1])

    projection[0, 0] += 1
    new_path = save_checkpoint(projection, tmp_path)
    assert SentenceEncoder.load(new_path).model_id != encoder.model_id
