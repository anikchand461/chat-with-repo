import os
import time

from langchain_postgres import PGVector
from sqlalchemy import func

from rag.embedding import EmbeddingModel


def _pg_connection_string() -> str:
    """Return a SQLAlchemy psycopg v3 URL from DATABASE_URL."""
    url = os.getenv("DATABASE_URL", "")
    if url.startswith("postgres://"):
        return "postgresql+psycopg://" + url[len("postgres://") :]
    if url.startswith("postgresql://"):
        return "postgresql+psycopg://" + url[len("postgresql://") :]
    return url


class VectorStore:

    def __init__(
        self,
        repository_name: str,
        persist_directory: str = "chroma_db",  # unused now; kept so existing callers don't need to change
        collection_name: str | None = None,
    ):
        self.embedding = EmbeddingModel().get_embedding_model()

        self.collection_name = collection_name or (
            repository_name.lower()
            .replace("/", "_")
            .replace("-", "_")
            .replace(" ", "_")
        )

        self.db = PGVector(
            embeddings=self.embedding,
            collection_name=self.collection_name,
            connection=_pg_connection_string(),
            use_jsonb=True,
            engine_args={"pool_pre_ping": True},
        )

    def count(self):
        """
        Number of vectors currently stored for this repository's collection.
        """
        try:
            with self.db._make_sync_session() as session:
                collection = self.db.get_collection(session)
                if not collection:
                    return 0
                return (
                    session.query(func.count(self.db.EmbeddingStore.id))
                    .filter(self.db.EmbeddingStore.collection_id == collection.uuid)
                    .scalar()
                    or 0
                )
        except Exception:
            return 0

    def clear(self):
        """
        Remove every document from this repository collection.
        """
        try:
            self.db.delete_collection()
            self.db.create_collection()
        except Exception:
            pass

    BATCH_SIZE = 64
    BATCH_PAUSE = 1.5      # minimum seconds between batches
    # Cohere trial keys also cap embedding tokens (100k/minute). Pace batches to
    # stay under this; set EMBED_TOKENS_PER_MINUTE=0 to disable (production keys).
    TOKENS_PER_MINUTE = int(os.getenv("EMBED_TOKENS_PER_MINUTE", "80000"))
    CHARS_PER_TOKEN = 3.5
    RATE_LIMIT_WAIT = 20   # seconds to wait after a 429 before retrying
    MAX_ATTEMPTS = 6

    def add_documents(self, documents, on_progress=None):
        """
        Embed and store documents in small batches. Embedding APIs rate-limit
        (Cohere trial keys allow 40 calls/minute), so pace the calls and wait
        out 429s instead of failing the whole indexing run.

        `on_progress(done, total)`, if given, is called after each batch -
        used to surface a short "indexing X/Y" status to the frontend.
        """
        total = len(documents)

        for start in range(0, total, self.BATCH_SIZE):
            batch = documents[start : start + self.BATCH_SIZE]

            for attempt in range(1, self.MAX_ATTEMPTS + 1):
                try:
                    self.db.add_documents(batch)
                    break
                except Exception as e:
                    # Retry Cohere rate limits (429) and transient Postgres/network
                    # hiccups so a single transient failure doesn't abort indexing.
                    msg = str(e).lower()
                    err_type = type(e).__name__
                    transient = (
                        "429" in str(e)
                        or "TooManyRequests" in err_type
                        or "timed out" in msg
                        or "timeout" in err_type.lower()
                        or "operationalerror" in err_type.lower()
                    )

                    if not transient or attempt == self.MAX_ATTEMPTS:
                        raise

                    print(
                        f"Batch upsert failed ({err_type}), waiting {self.RATE_LIMIT_WAIT}s "
                        f"(attempt {attempt}/{self.MAX_ATTEMPTS})..."
                    )
                    time.sleep(self.RATE_LIMIT_WAIT)

            done = min(start + self.BATCH_SIZE, total)
            print(f"Indexed {done}/{total} chunks")

            if on_progress:
                on_progress(done, total)

            if start + self.BATCH_SIZE < total:
                pause = self.BATCH_PAUSE

                if self.TOKENS_PER_MINUTE > 0:
                    tokens = sum(len(d.page_content) for d in batch) / self.CHARS_PER_TOKEN
                    pause = max(pause, tokens / self.TOKENS_PER_MINUTE * 60)

                time.sleep(pause)

    def similarity_search(
        self,
        query: str,
        k: int = 5,
    ):
        return self.db.similarity_search(
            query=query,
            k=k,
        )

    def get_vector_store(self):
        return self.db
