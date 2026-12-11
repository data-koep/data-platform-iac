"""Offline-Testvektoren und optionales CPU-Modell."""

import hashlib
import importlib
import re
from typing import Protocol


class Embedder(Protocol):
    def embed_texts(self, texts: list[str]) -> list[list[float]]: ...


class HashNGramEmbedder:
    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        result = []
        for text in texts:
            vector = [0.0] * 384
            for token in re.findall(r"\w+", text.casefold()):
                padded = f" {token} "
                for i in range(len(padded) - 2):
                    h = int.from_bytes(
                        hashlib.blake2s(padded[i : i + 3].encode(), digest_size=4).digest()
                    )
                    vector[h % 384] += 1 if h & 512 else -1
            result.append(vector)
        return result


class FastEmbedder:
    def __init__(self) -> None:
        self.model = importlib.import_module("fastembed").TextEmbedding(
            model_name="BAAI/bge-small-en-v1.5", threads=2
        )

    def token_count(self, text: str) -> int:
        encoded = self.model.model.tokenizer.encode(text, add_special_tokens=False)
        return len(encoded.ids) + sum(len(chunk.ids) for chunk in encoded.overflowing)

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        return [v.tolist() for v in self.model.embed(texts, batch_size=8)]
