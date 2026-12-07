"""Build and reload a real, disposable FAISS index without a model provider."""

import hashlib
import json
import re
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from langchain_core.embeddings import Embeddings

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.builtin_knowledge_service import BuiltinKnowledgeService
from app.utils import ResourceUtils


class LexicalEmbeddings(Embeddings):
    """Offline feature hashing for the synthetic corpus."""

    def embed_query(self, text: str) -> list[float]:
        vector = [0.0] * 256
        for token in set(re.findall(r"[a-z]+", text.lower())):
            slot = hashlib.sha256(token.encode()).digest()[0]
            vector[slot] += 1
        norm = sum(value * value for value in vector) ** 0.5
        return [value / norm for value in vector] if norm else vector

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [self.embed_query(text) for text in texts]


class SyntheticKnowledge(BuiltinKnowledgeService):
    def _all_corpus(self) -> list[dict]:
        source = Path(__file__).resolve().parents[1] / "resources/synthetic_knowledge.json"
        return json.loads(source.read_text(encoding="utf-8-sig"))

    def _ensure_embeddings(self) -> Embeddings:
        return LexicalEmbeddings()


def main() -> None:
    with TemporaryDirectory() as directory:
        ResourceUtils.init(directory)
        assert SyntheticKnowledge()._load_db() is None
        result = SyntheticKnowledge().rebuild_index()
        assert result["chunk_count"] == 3
        db = SyntheticKnowledge()._load_db()
        assert db.index.ntotal == 3
        hit = db.similarity_search("queue replay checkpoint idempotency", k=1)[0]
        assert hit.metadata["title"] == "Queue replay"
        index_file = Path(directory) / "faiss_index_knowledge" / "index.pkl"
        with index_file.open("ab") as handle:
            handle.write(b"tampered")
        assert SyntheticKnowledge()._load_db() is None
        print("FAISS build, reload, retrieval, missing and tampered index checks passed")


if __name__ == "__main__":
    main()
