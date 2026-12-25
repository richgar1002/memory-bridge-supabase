"""Tests for embeddings module."""

import pytest
from unittest.mock import AsyncMock, MagicMock, patch
from embeddings import (
    chunk_text,
    compute_chunk_hash,
    embed_memory_chunks,
    get_default_embed_model,
    get_embedding,
    hybrid_search,
)


class TestChunkText:

    def test_short_text_single_chunk(self):
        chunks = chunk_text("Short text", max_tokens=100)
        assert len(chunks) == 1
        assert "Short text" in chunks[0]

    def test_empty_text(self):
        chunks = chunk_text("")
        assert len(chunks) == 0

    def test_none_text(self):
        chunks = chunk_text(None)
        assert len(chunks) == 0

    def test_long_text_multiple_chunks(self):
        words = [f"word{i}" for i in range(200)]
        text = " ".join(words)
        chunks = chunk_text(text, max_tokens=50, overlap=10)
        assert len(chunks) > 1

    def test_paragraphs_preserved(self):
        text = "Paragraph one.\n\nParagraph two.\n\nParagraph three."
        chunks = chunk_text(text, max_tokens=500)
        assert len(chunks) >= 1
        assert "Paragraph one" in chunks[0]


class TestComputeChunkHash:

    def test_hash_deterministic(self):
        h1 = compute_chunk_hash("content", 0)
        h2 = compute_chunk_hash("content", 0)
        assert h1 == h2

    def test_hash_changes_with_index(self):
        h1 = compute_chunk_hash("content", 0)
        h2 = compute_chunk_hash("content", 1)
        assert h1 != h2

    def test_hash_changes_with_text(self):
        h1 = compute_chunk_hash("content a", 0)
        h2 = compute_chunk_hash("content b", 0)
        assert h1 != h2


class TestEmbedMemoryChunks:

    @pytest.fixture
    def mock_client(self):
        client = MagicMock()
        client.get_embeddings_for_memory.return_value = []
        client.create_embedding.return_value = {"id": "emb-1"}
        client.delete_embeddings_for_memory.return_value = 0
        client.user_id = "test-user"
        return client

    async def test_embed_skips_when_unchanged(self, mock_client):
        existing = [
            {"chunk_hash": compute_chunk_hash("Test Title\n\nTest body", 0), "chunk_index": 0}
        ]
        mock_client.get_embeddings_for_memory.return_value = existing

        with patch("embeddings.get_embedding", new_callable=AsyncMock, return_value=[0.1] * 1536):
            count = await embed_memory_chunks(
                memory_client=mock_client,
                memory_id="mem-1",
                title="Test Title",
                content="Test body",
            )
        assert count == 0

    async def test_embed_creates_chunks(self, mock_client):
        mock_client.get_embeddings_for_memory.return_value = []

        with patch("embeddings.get_embedding", new_callable=AsyncMock, return_value=[0.1] * 1536):
            count = await embed_memory_chunks(
                memory_client=mock_client,
                memory_id="mem-1",
                title="Test Title",
                content="Test content here",
            )
        assert count >= 1
        mock_client.create_embedding.assert_called()


class TestHybridSearch:

    @pytest.fixture
    def mock_client(self):
        client = MagicMock()
        client.user_id = "test-user"
        return client

    async def test_hybrid_search_combines_results(self, mock_client):
        mock_client.search.return_value = [
            {"id": "1", "title": "Result 1", "content": "test", "rank": 0.8}
        ]
        with patch("embeddings.semantic_search", new_callable=AsyncMock, return_value=[
            {"memory_id": "2", "title": "Result 2", "chunk_text": "test", "similarity": 0.95}
        ]):
            results = await hybrid_search(mock_client, "test query", limit=5)
        assert len(results) >= 1
        ids = [r.get("id") or r.get("memory_id") for r in results]
        assert "1" in ids or "2" in ids

    async def test_hybrid_search_deduplicates(self, mock_client):
        mock_client.search.return_value = [
            {"id": "same-id", "title": "Shared", "content": "test"}
        ]
        with patch("embeddings.semantic_search", new_callable=AsyncMock, return_value=[
            {"memory_id": "same-id", "title": "Shared", "chunk_text": "test", "similarity": 0.9}
        ]):
            results = await hybrid_search(mock_client, "test query", limit=5)
        assert len(results) == 1


class TestEmbeddingProvider:

    def test_default_model_ollama(self, monkeypatch):
        monkeypatch.setenv("EMBEDDING_PROVIDER", "ollama")
        assert get_default_embed_model() == "nomic-embed-text"

    def test_default_model_openai(self, monkeypatch):
        monkeypatch.setenv("EMBEDDING_PROVIDER", "openai")
        assert get_default_embed_model() == "text-embedding-3-small"

    def test_default_model_unset_defaults_to_ollama(self, monkeypatch):
        monkeypatch.delenv("EMBEDDING_PROVIDER", raising=False)
        assert get_default_embed_model() == "nomic-embed-text"

    async def test_get_embedding_dispatches_to_ollama(self, monkeypatch):
        monkeypatch.setenv("EMBEDDING_PROVIDER", "ollama")
        with patch("embeddings._get_embedding_ollama", new_callable=AsyncMock, return_value=[0.1] * 1536) as mock_ollama:
            with patch("embeddings._get_embedding_openai", new_callable=AsyncMock) as mock_openai:
                result = await get_embedding("hello", model="nomic-embed-text")
        mock_ollama.assert_called_once_with("hello", "nomic-embed-text")
        mock_openai.assert_not_called()
        assert len(result) == 1536

    async def test_get_embedding_dispatches_to_openai(self, monkeypatch):
        monkeypatch.setenv("EMBEDDING_PROVIDER", "openai")
        with patch("embeddings._get_embedding_openai", new_callable=AsyncMock, return_value=[0.2] * 1536) as mock_openai:
            with patch("embeddings._get_embedding_ollama", new_callable=AsyncMock) as mock_ollama:
                result = await get_embedding("hello", model="text-embedding-3-small")
        mock_openai.assert_called_once_with("hello", "text-embedding-3-small")
        mock_ollama.assert_not_called()
        assert len(result) == 1536

    async def test_get_embedding_resolves_none_model(self, monkeypatch):
        monkeypatch.setenv("EMBEDDING_PROVIDER", "openai")
        with patch("embeddings._get_embedding_openai", new_callable=AsyncMock, return_value=[0.3] * 1536) as mock_openai:
            await get_embedding("hello", model=None)
        mock_openai.assert_called_once_with("hello", "text-embedding-3-small")

    async def test_embed_memory_chunks_resolves_none_model(self, monkeypatch):
        monkeypatch.setenv("EMBEDDING_PROVIDER", "openai")
        mock_client = MagicMock()
        mock_client.get_embeddings_for_memory.return_value = []
        mock_client.create_embedding.return_value = {"id": "emb-1"}

        with patch("embeddings.get_embedding", new_callable=AsyncMock, return_value=[0.1] * 1536):
            await embed_memory_chunks(mock_client, "mem-1", "Title", "Content", model=None)

        call_kwargs = mock_client.create_embedding.call_args.kwargs
        assert call_kwargs["model"] == "text-embedding-3-small"