import copy
import json
import math

import pytest

from fleet_embedding import EMBEDDING_SAMPLES, MAX_EMBEDDING_DIMENSIONS, validate_embedding_response


def test_fixed_samples_and_known_pairwise_scores():
    assert EMBEDDING_SAMPLES == (
        "A cat is sleeping on the sofa.",
        "A kitten is resting on the couch.",
        "The database backup completed successfully.",
    )
    payload = {"embeddings": [[1, 0], [1, 1], [0, 1]]}
    original = copy.deepcopy(payload)
    result = validate_embedding_response(payload)
    assert result["ok"] is True
    assert result["test_type"] == "embedding"
    assert result["operation"] == "embed"
    assert result["embedding"]["count"] == 3
    assert result["embedding"]["dimensions"] == 2
    assert result["embedding"]["similarities"] == pytest.approx({
        "related": 1 / math.sqrt(2), "unrelated_a": 0, "unrelated_b": 1 / math.sqrt(2),
    })
    assert payload == original


@pytest.mark.parametrize("vectors,expected", [
    ([[1, 0], [1, 0], [0, 1]], True),
    ([[1, 0], [-1, 0], [1, 0]], False),
    ([[1], [1], [1]], False),
])
def test_semantic_order_is_observation_not_pass_criterion(vectors, expected):
    result = validate_embedding_response({"embeddings": vectors})
    assert result["ok"] is True
    assert result["embedding"]["related_more_similar"] is expected


@pytest.mark.parametrize("scale", [1e308, 1e-308, 5e-324])
def test_extreme_finite_components_have_stable_cosine(scale):
    result = validate_embedding_response({"embeddings": [
        [scale, scale], [scale, -scale], [-scale, -scale],
    ]})
    assert result["ok"] is True
    assert result["embedding"]["similarities"] == pytest.approx({
        "related": 0, "unrelated_a": -1, "unrelated_b": 0,
    })
    assert all(math.isfinite(v) and -1 <= v <= 1 for v in result["embedding"]["similarities"].values())
    json.dumps(result, allow_nan=False)


@pytest.mark.parametrize("payload,code", [
    (None, "invalid_embedding_response"),
    ([], "invalid_embedding_response"),
    ({"error": "endpoint failed"}, "embedding_endpoint_error"),
    ({}, "embedding_count_mismatch"),
    ({"embedding": [1]}, "embedding_count_mismatch"),
    ({"embeddings": [[1], [1]]}, "embedding_count_mismatch"),
    ({"embeddings": [[1]] * 4}, "embedding_count_mismatch"),
    ({"embeddings": [[], [], []]}, "invalid_embedding_vector"),
    ({"embeddings": [[1], None, [1]]}, "invalid_embedding_vector"),
    ({"embeddings": [[1], [1, 2], [1]]}, "embedding_dimension_mismatch"),
    ({"embeddings": [[1], [0], [1]]}, "zero_embedding_vector"),
])
def test_malformed_vectors_return_concrete_errors(payload, code):
    result = validate_embedding_response(payload)
    assert result["ok"] is False
    assert result["error"]["code"] == code
    assert result["error"]["message"]
    assert "similarities" not in result["embedding"]


@pytest.mark.parametrize("value", [True, False, "1", None, {}, float("nan"), float("inf"), -float("inf"), 10 ** 1000])
def test_reject_invalid_components(value):
    result = validate_embedding_response({"embeddings": [[1, 2], [value, 1], [2, 3]]})
    assert result["ok"] is False
    assert result["error"]["code"] == "invalid_embedding_value"


def test_returns_no_generation_metrics_or_raw_vectors():
    result = validate_embedding_response({"embeddings": [[1], [1], [-1]], "tokens_per_s": 99})
    assert set(result) == {"ok", "test_type", "operation", "embedding", "error"}
    assert "embeddings" not in result["embedding"]
    assert not {"tokens_per_s", "ttft_ms", "response", "eval_count", "fallback"}.intersection(result)


@pytest.mark.parametrize("extra,ok", [(0, True), (1, False)])
def test_dimension_limit(extra, ok):
    vector = [1.0] * (MAX_EMBEDDING_DIMENSIONS + extra)
    result = validate_embedding_response({"embeddings": [vector, vector, vector]})
    assert result["ok"] is ok
    if not ok:
        assert result["error"]["code"] == "embedding_dimension_limit"


def test_signed_zero_vector_rejected():
    result = validate_embedding_response({"embeddings": [[1, 0], [-0.0, 0.0], [1, 0]]})
    assert result["error"]["code"] == "zero_embedding_vector"


def test_endpoint_error_wins_over_valid_vectors():
    result = validate_embedding_response({"error": "failed", "embeddings": [[1], [1], [1]]})
    assert result["error"]["code"] == "embedding_endpoint_error"


def test_mixed_extreme_components_are_finite():
    result = validate_embedding_response({"embeddings": [[1e308, 5e-324], [1e308, -5e-324], [-1e308, 5e-324]]})
    assert result["ok"] is True
    assert result["embedding"]["similarities"] == pytest.approx({"related": 1, "unrelated_a": -1, "unrelated_b": -1})
    json.dumps(result, allow_nan=False)
