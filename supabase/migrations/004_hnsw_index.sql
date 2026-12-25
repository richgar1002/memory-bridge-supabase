-- Migration 004: Replace IVFFlat with HNSW for memory_embeddings vector index.
-- IVFFlat with lists=100 needs ~10k rows before it beats a seq scan.
-- HNSW delivers accurate ANN at any dataset size with no minimum row requirement.

DROP INDEX IF EXISTS idx_memory_embeddings_vector;

CREATE INDEX idx_memory_embeddings_vector
  ON memory_embeddings
  USING hnsw (embedding vector_cosine_ops)
  WITH (m = 16, ef_construction = 64);
