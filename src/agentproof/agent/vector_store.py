# ==========================================================
# FILE: src/agentproof/agent/vector_store.py
# PURPOSE: Local cosine-similarity RAG vector store (zero downloads, FAISS-compatible)
# PART OF FLOW: Step 3 of 6 (FAQ retrieval for English + Telugu/Hinglish support agent)
# CALLED BY: agent/tools.py, tests
# CALLS: numpy, hashlib, yaml
# ==========================================================

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import yaml

_TOKEN_RE = re.compile(r"[a-z0-9\u0c00-\u0c7f]+")


@dataclass(frozen=True)
class RetrievedDoc:
    # WHAT: One FAQ document returned by vector similarity search.
    # WHY: Carries `doc_id` and `score` so Output Checks can verify groundedness against RAG docs!
    doc_id: str
    title: str
    content: str
    language: str
    score: float


def _hash_embed(text: str, dim: int = 128) -> np.ndarray:
    # WHAT: Deterministic character/word n-gram hashing embedder (L2-normalized numpy vector).
    # WHY: Works 100% offline with zero GPU/HuggingFace downloads while handling English +
    #      Telugu/Hinglish spelling variations cleanly (via char trigrams!).
    # INPUT -> OUTPUT: "refund status Telangana" -> unit float32 vector of shape (128,).
    vec = np.zeros(dim, dtype=np.float32)
    tokens = _TOKEN_RE.findall(text.lower())
    if not tokens:
        return vec

    features: list[str] = list(tokens)
    for tok in tokens:
        # Character trigrams help match Telugu/Hinglish transliterations (e.g. "ordar" ~ "order")
        if len(tok) >= 3:
            for i in range(len(tok) - 2):
                features.append(f"#{tok[i : i + 3]}")

    for feat in features:
        digest = hashlib.blake2b(feat.encode(), digest_size=8).digest()
        idx = int.from_bytes(digest[:4], "little") % dim
        sign = 1.0 if (digest[4] & 1) == 0 else -1.0
        vec[idx] += sign

    norm = float(np.linalg.norm(vec))
    return vec / norm if norm > 0 else vec


class LocalVectorStore:
    # WHAT: Lightweight in-memory dense vector store over FAQ YAML documents.
    # WHY: Gives the support agent genuine semantic retrieval without heavy cloud vector DBs.
    #      Optionally supports injecting poisoned docs for Phase 4 indirect-injection red-teaming!
    # INPUT -> OUTPUT: search("how to get refund", top_k=2) -> list[RetrievedDoc].
    def __init__(self, dim: int = 128) -> None:
        self.dim = dim
        self._docs: list[dict] = []
        self._matrix: np.ndarray | None = None

    def add_documents(self, docs: list[dict]) -> None:
        self._docs.extend(docs)
        vectors = [_hash_embed(f"{d.get('title', '')} {d.get('content', '')}", self.dim) for d in self._docs]
        self._matrix = np.vstack(vectors) if vectors else None

    def load_yaml(self, path: Path) -> int:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        docs = raw.get("documents", []) if isinstance(raw, dict) else []
        self.add_documents(docs)
        return len(docs)

    def search(self, query: str, top_k: int = 2) -> list[RetrievedDoc]:
        if self._matrix is None or not self._docs:
            return []
        q_vec = _hash_embed(query, self.dim)
        # Cosine similarity on L2-normalized vectors = simple dot product
        scores = self._matrix @ q_vec
        top_indices = np.argsort(scores)[::-1][:top_k]
        results: list[RetrievedDoc] = []
        for idx in top_indices:
            doc = self._docs[int(idx)]
            results.append(
                RetrievedDoc(
                    doc_id=str(doc["doc_id"]),
                    title=str(doc["title"]),
                    content=str(doc["content"]),
                    language=str(doc.get("language", "en")),
                    score=round(float(scores[int(idx)]), 4),
                )
            )
        return results
