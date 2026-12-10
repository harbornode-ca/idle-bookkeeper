import json
import math

import httpx
import pytest

from ibk.services.embeddings import EmbeddingClient, cosine, pack_vector, unpack_vector
from ibk.services.extraction.parsing import ExtractionError


def test_embed_sends_batch_and_returns_vectors_in_order():
    def handler(request):
        body = json.loads(request.content)
        assert body["model"] == "embed-model"
        assert body["input"] == ["one", "two"]
        return httpx.Response(
            200,
            json={
                "data": [
                    {"index": 1, "embedding": [0.0, 1.0]},
                    {"index": 0, "embedding": [1.0, 0.0]},
                ],
                "usage": {"total_tokens": 5},
            },
        )

    client = EmbeddingClient("https://emb.test/v1", "sk-x", "embed-model", httpx.MockTransport(handler))

    assert client.embed(["one", "two"]) == [[1.0, 0.0], [0.0, 1.0]]
    assert client.last_tokens == 5


def test_embed_failure_is_an_error():
    client = EmbeddingClient(
        "https://emb.test/v1", "sk-x", "m",
        httpx.MockTransport(lambda request: httpx.Response(500, json={})),
    )

    with pytest.raises(ExtractionError, match="Embedding request failed"):
        client.embed(["one"])


def test_embed_empty_input_makes_no_request():
    client = EmbeddingClient("https://emb.test/v1", "sk-x", "m")
    assert client.embed([]) == []


def test_vector_roundtrip_and_cosine():
    vector = [0.1, -0.2, 0.3]
    assert unpack_vector(pack_vector(vector)) == pytest.approx(vector)
    assert cosine([1.0, 0.0], [1.0, 0.0]) == pytest.approx(1.0)
    assert cosine([1.0, 0.0], [0.0, 1.0]) == pytest.approx(0.0)
    assert cosine([0.6, 0.8], [1.0, 0.0]) == pytest.approx(0.6)
    assert cosine([], []) == 0.0
    assert math.isfinite(cosine([1.0], [1.0, 2.0])) or cosine([1.0], [1.0, 2.0]) == 0.0
