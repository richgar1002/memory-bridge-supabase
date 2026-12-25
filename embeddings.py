"""
Memory Bridge - Vector Embeddings
Add semantic search using Ollama embeddings
"""

import asyncio
import hashlib
import logging
import os
from typing import Optional

import httpx

logger = logging.getLogger(__name__)

OLLAMA_URL = os.getenv("OLLAMA_URL", "http://localhost:11434")


KNOWN_MODEL_DIMENSIONS: dict = {
    "nomic-embed-text": 768,
    "text-embedding-3-small": 1536,
    "text-embedding-3-large": 3072,
    "text-embedding-ada-002": 1536,
}


def get_default_embed_model() -> str:
    """Return default embedding model for the active EMBEDDING_PROVIDER."""
    provider = os.getenv("EMBEDDING_PROVIDER", "ollama").lower()
    if provider == "openai":
        return "text-embedding-3-small"
    return "nomic-embed-text"


def get_expected_embedding_dimension(model: Optional[str] = None) -> Optional[int]:
    """Return the expected vector dimension for a model, or None if unknown."""
    if model is None:
        model = get_default_embed_model()
    return KNOWN_MODEL_DIMENSIONS.get(model)


async def _get_embedding_ollama(text: str, model: str) -> list:
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.post(
                f"{OLLAMA_URL}/api/embeddings",
                json={"model": model, "prompt": text},
            )
            return response.json().get("embedding", [])
    except Exception as e:
        logger.warning("Ollama embedding request failed: %s", e)
        return []


async def _get_embedding_openai(text: str, model: str) -> list:
    try:
        import openai
    except ImportError:
        raise RuntimeError("openai package not installed; run: pip install openai")
    try:
        client = openai.AsyncOpenAI()
        response = await client.embeddings.create(input=text, model=model)
        return response.data[0].embedding
    except Exception as e:
        logger.warning("OpenAI embedding request failed: %s", e)
        return []


async def get_embedding(text: str, model: Optional[str] = None) -> list:
    """Get embedding from the configured provider (EMBEDDING_PROVIDER env var).

    Providers: ollama (default), openai.
    """
    provider = os.getenv("EMBEDDING_PROVIDER", "ollama").lower()
    if model is None:
        model = get_default_embed_model()
    if provider == "openai":
        return await _get_embedding_openai(text, model)
    return await _get_embedding_ollama(text, model)


async def semantic_search(memory_client, query: str, limit: int = 5, model: Optional[str] = None) -> list:
    """Search memories by vector similarity using the pgvector RPC."""
    embedding = await get_embedding(query, model=model)
    if not embedding:
        return []
    return memory_client.semantic_search(embedding, limit=limit)


def chunk_text(text: str, max_tokens: int = 256, overlap: int = 32) -> list:
    """Split text into chunks of approximately max_tokens tokens.

    Uses a simple character-based split as a baseline. Each chunk is returned
    as a string. Overlap allows adjacent chunks to share boundary context.
    """
    if not text or not text.strip():
        return []

    text = text.strip()
    chunk_size = max(256, max_tokens * 4)  # rough char estimate
    overlap_chars = max(0, overlap * 4)

    chunks = []
    start = 0
    while start < len(text):
        end = start + chunk_size
        chunk = text[start:end]
        chunks.append(chunk)
        start += chunk_size - overlap_chars
        if start >= len(text):
            break

    return chunks if chunks else [text]


def compute_chunk_hash(text: str, chunk_index: int = 0) -> str:
    """Return SHA-256 hex digest of text + chunk_index for change detection."""
    return hashlib.sha256(f"{chunk_index}:{text}".encode()).hexdigest()


async def embed_memory_chunks(
    memory_client,
    memory_id: str,
    title: str,
    content: str,
    model: Optional[str] = None,
    max_tokens: int = 256,
    overlap: int = 32,
    force: bool = False,
) -> int:
    """Chunk memory content and store vector embeddings.

    Returns the number of chunks successfully embedded. Skips unchanged chunks
    unless force=True. Chunks are embedded concurrently via asyncio.gather.
    """
    if model is None:
        model = get_default_embed_model()
    full_text = f"{title}\n\n{content}"
    chunks = chunk_text(full_text, max_tokens=max_tokens, overlap=overlap)

    existing = memory_client.get_embeddings_for_memory(memory_id) or []
    existing_hashes = {e.get("chunk_hash") for e in existing if e.get("chunk_hash")}

    async def _embed_one(i: int, chunk: str) -> int:
        chunk_hash = compute_chunk_hash(chunk, i)
        if not force and chunk_hash in existing_hashes:
            return 0
        embedding = await get_embedding(chunk, model=model)
        if not embedding:
            return 0
        memory_client.create_embedding(
            memory_id=memory_id,
            chunk_index=i,
            chunk_text=chunk,
            chunk_hash=chunk_hash,
            embedding=embedding,
            model=model,
        )
        return 1

    results = await asyncio.gather(*[_embed_one(i, chunk) for i, chunk in enumerate(chunks)])
    return sum(results)


async def hybrid_search(memory_client, query: str, limit: int = 5, model: Optional[str] = None) -> list:
    """Combine FTS and semantic search, deduped by memory id."""
    fts_results = memory_client.search(query, limit=limit)
    semantic_results = await semantic_search(memory_client, query, limit=limit, model=model)

    seen: set = set()
    combined = []
    for m in semantic_results + fts_results:
        mid = m.get("id") or m.get("memory_id")
        if mid and mid not in seen:
            seen.add(mid)
            combined.append(m)
    return combined[:limit]


if __name__ == "__main__":
    async def _main() -> None:
        print("Testing embedding...")
        emb = await get_embedding("Hello world")
        print(f"Embedding length: {len(emb)}")
        print("\nTesting embedding for query...")
        test_emb = await get_embedding("EURUSD trading")
        print(f"Query embedding length: {len(test_emb)}")

    asyncio.run(_main())
