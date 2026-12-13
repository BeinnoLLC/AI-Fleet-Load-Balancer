"""Pure validation for the fixed three-sample embedding diagnostic."""

import math


MAX_EMBEDDING_DIMENSIONS = 16384

EMBEDDING_SAMPLES = (
    "A cat is sleeping on the sofa.",
    "A kitten is resting on the couch.",
    "The database backup completed successfully.",
)


def validate_embedding_response(payload):
    """Validate an Ollama /api/embed response without making network calls."""
    def fail(code, message):
        return {
            "ok": False,
            "test_type": "embedding",
            "operation": "embed",
            "embedding": {"validation": "invalid"},
            "error": {"code": code, "message": message},
        }

    if not isinstance(payload, dict):
        return fail("invalid_embedding_response", "Embedding response must be an object.")
    if payload.get("error"):
        return fail("embedding_endpoint_error", "Embedding endpoint reported an error.")
    vectors = payload.get("embeddings")
    if not isinstance(vectors, list) or len(vectors) != len(EMBEDDING_SAMPLES):
        return fail("embedding_count_mismatch", "Expected exactly three embedding vectors.")

    dimensions = None
    normalized = []
    for index, vector in enumerate(vectors, 1):
        if not isinstance(vector, list) or not vector:
            return fail("invalid_embedding_vector", f"Embedding {index} must be a nonempty numeric array.")
        if len(vector) > MAX_EMBEDDING_DIMENSIONS:
            return fail("embedding_dimension_limit", "Embedding exceeds the diagnostic dimension limit.")
        if dimensions is None:
            dimensions = len(vector)
        elif len(vector) != dimensions:
            return fail("embedding_dimension_mismatch", "Embedding vectors must have equal dimensions.")
        values = []
        for value in vector:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return fail("invalid_embedding_value", f"Embedding {index} contains a nonnumeric component.")
            try:
                number = float(value)
            except (OverflowError, ValueError):
                return fail("invalid_embedding_value", f"Embedding {index} contains an unrepresentable component.")
            if not math.isfinite(number):
                return fail("invalid_embedding_value", f"Embedding {index} contains a nonfinite component.")
            values.append(number)
        scale = max(abs(value) for value in values)
        if scale == 0:
            return fail("zero_embedding_vector", f"Embedding {index} has zero norm.")
        scaled = [value / scale for value in values]
        norm = math.sqrt(math.fsum(value * value for value in scaled))
        normalized.append([value / norm for value in scaled])

    def cosine(left, right):
        score = math.fsum(a * b for a, b in zip(normalized[left], normalized[right]))
        return max(-1.0, min(1.0, score))

    similarities = {
        "related": cosine(0, 1),
        "unrelated_a": cosine(0, 2),
        "unrelated_b": cosine(1, 2),
    }
    return {
        "ok": True,
        "test_type": "embedding",
        "operation": "embed",
        "embedding": {
            "validation": "valid",
            "count": len(vectors),
            "dimensions": dimensions,
            "similarities": similarities,
            "related_more_similar": similarities["related"] > max(
                similarities["unrelated_a"], similarities["unrelated_b"]
            ),
            "observation": "Similarity ordering is an observation, not a semantic quality pass criterion.",
        },
        "error": None,
    }
