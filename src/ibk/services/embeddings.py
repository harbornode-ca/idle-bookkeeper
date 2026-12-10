from __future__ import annotations

import logging
from array import array

import httpx

from ibk.services.extraction.parsing import ExtractionError

logger = logging.getLogger(__name__)


class EmbeddingClient:
    """Embeddings through an OpenAI-compatible API, cached by the caller."""

    def __init__(
        self,
        endpoint: str,
        api_key: str,
        model: str,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.endpoint = endpoint.rstrip("/")
        self.api_key = api_key
        self.model = model
        self._transport = transport
        self.last_tokens = 0

    def embed(self, texts: list[str]) -> list[list[float]]:
        self.last_tokens = 0
        if not texts:
            return []
        body = {"model": self.model, "input": texts}
        try:
            with httpx.Client(transport=self._transport, timeout=120) as client:
                response = client.post(
                    f"{self.endpoint}/embeddings",
                    headers={"Authorization": f"Bearer {self.api_key}"},
                    json=body,
                )
            response.raise_for_status()
            payload = response.json()
            usage = payload.get("usage") or {}
            tokens = int(usage.get("total_tokens") or usage.get("prompt_tokens") or 0)
            self.last_tokens = tokens
            logger.info("Embedding request used %s tokens for %s texts", tokens, len(texts))
            items = sorted(payload["data"], key=lambda item: item["index"])
            return [[float(value) for value in item["embedding"]] for item in items]
        except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError) as exc:
            raise ExtractionError(f"Embedding request failed: {exc}") from exc


def pack_vector(vector: list[float]) -> bytes:
    return array("f", vector).tobytes()


def unpack_vector(blob: bytes) -> list[float]:
    values = array("f")
    values.frombytes(blob)
    return values.tolist()


def cosine(left: list[float], right: list[float]) -> float:
    if not left or len(left) != len(right):
        return 0.0
    dot = sum(a * b for a, b in zip(left, right, strict=True))
    norm_left = sum(a * a for a in left) ** 0.5
    norm_right = sum(b * b for b in right) ** 0.5
    if norm_left == 0 or norm_right == 0:
        return 0.0
    return dot / (norm_left * norm_right)


def best_match(vector: list[float], candidates: list[tuple[int, list[float]]]) -> tuple[int, float] | None:
    best: tuple[int, float] | None = None
    for ref_id, candidate in candidates:
        score = cosine(vector, candidate)
        if best is None or score > best[1]:
            best = (ref_id, score)
    return best
