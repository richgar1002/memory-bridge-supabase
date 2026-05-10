-- Memory Bridge - Production RLS
-- Enable Row-Level Security for production

-- Enable RLS on all tables
ALTER TABLE public.profiles ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.collections ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.memories ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.memory_embeddings ENABLE ROW LEVEL SECURITY;

-- Drop existing policies (if any)
DROP POLICY IF EXISTS "Users can view own profile" ON public.profiles;
DROP POLICY IF EXISTS "Users can update own profile" ON public.profiles;
DROP POLICY IF EXISTS "Users can view own collections" ON public.collections;
DROP POLICY IF EXISTS "Users can create collections" ON public.collections;
DROP POLICY IF EXISTS "Users can update own collections" ON public.collections;
DROP POLICY IF EXISTS "Users can delete own collections" ON public.collections;
DROP POLICY IF EXISTS "Users can view own memories" ON public.memories;
DROP POLICY IF EXISTS "Users can create memories" ON public.memories;
DROP POLICY IF EXISTS "Users can update own memories" ON public.memories;
DROP POLICY IF EXISTS "Users can delete own memories" ON public.memories;
DROP POLICY IF EXISTS "Users can view own embeddings" ON public.memory_embeddings;
DROP POLICY IF EXISTS "Users can create own embeddings" ON public.memory_embeddings;
DROP POLICY IF EXISTS "Users can delete own embeddings" ON public.memory_embeddings;

-- Profiles: users can only see/edit their own profile
CREATE POLICY "Users can view own profile" ON public.profiles
    FOR SELECT USING (auth.uid() = id);

CREATE POLICY "Users can update own profile" ON public.profiles
    FOR UPDATE USING (auth.uid() = id);

-- Collections: users can only see their own collections
CREATE POLICY "Users can view own collections" ON public.collections
    FOR SELECT USING (auth.uid() = user_id);

CREATE POLICY "Users can create collections" ON public.collections
    FOR INSERT WITH CHECK (auth.uid() = user_id);

CREATE POLICY "Users can update own collections" ON public.collections
    FOR UPDATE USING (auth.uid() = user_id);

CREATE POLICY "Users can delete own collections" ON public.collections
    FOR DELETE USING (auth.uid() = user_id);

-- Memories: users can only see their own memories
CREATE POLICY "Users can view own memories" ON public.memories
    FOR SELECT USING (auth.uid() = user_id);

CREATE POLICY "Users can create memories" ON public.memories
    FOR INSERT WITH CHECK (auth.uid() = user_id);

CREATE POLICY "Users can update own memories" ON public.memories
    FOR UPDATE USING (auth.uid() = user_id);

CREATE POLICY "Users can delete own memories" ON public.memories
    FOR DELETE USING (auth.uid() = user_id);

-- Embeddings: users can only see their own
CREATE POLICY "Users can view own embeddings" ON public.memory_embeddings
    FOR SELECT USING (
        EXISTS (
            SELECT 1 FROM public.memories m 
            WHERE m.id = memory_embeddings.memory_id 
            AND m.user_id = auth.uid()
        )
    );

CREATE POLICY "Users can create own embeddings" ON public.memory_embeddings
    FOR INSERT WITH CHECK (
        EXISTS (
            SELECT 1 FROM public.memories m 
            WHERE m.id = memory_embeddings.memory_id 
            AND m.user_id = auth.uid()
        )
    );

CREATE POLICY "Users can delete own embeddings" ON public.memory_embeddings
    FOR DELETE USING (
        EXISTS (
            SELECT 1 FROM public.memories m 
            WHERE m.id = memory_embeddings.memory_id 
            AND m.user_id = auth.uid()
        )
    );

-- Function for search (allows user to search their own memories)
CREATE OR REPLACE FUNCTION public.search_user_memories(
    search_query TEXT,
    search_limit INT DEFAULT 10
)
RETURNS TABLE (
    id UUID,
    title TEXT,
    content TEXT,
    rank float
) AS $$
BEGIN
    RETURN QUERY
    SELECT
        m.id,
        m.title,
        m.content,
        ts_rank(m.searchable, plainto_tsquery('english', search_query)) AS rank
    FROM public.memories m
    WHERE m.user_id = auth.uid()
        AND m.searchable @@ plainto_tsquery('english', search_query)
    ORDER BY ts_rank(m.searchable, plainto_tsquery('english', search_query)) DESC
    LIMIT search_limit;
END;
$$ LANGUAGE plpgsql;

-- Grant execute on search function
GRANT EXECUTE ON FUNCTION public.search_user_memories TO anon, authenticated, service_role;

-- ============================================
-- Hub Upgrade RLS Policies
-- ============================================

-- Enable RLS on new hub tables
ALTER TABLE public.sync_links ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.memory_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.sync_conflicts ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.derived_memories ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.agent_tasks ENABLE ROW LEVEL SECURITY;

-- Sync Links policies
DROP POLICY IF EXISTS "Users can manage own sync_links" ON public.sync_links;
CREATE POLICY "Users can manage own sync_links" ON public.sync_links
    FOR ALL
    USING (auth.uid() = user_id)
    WITH CHECK (auth.uid() = user_id);

-- Memory Events policies
DROP POLICY IF EXISTS "Users can manage own memory_events" ON public.memory_events;
CREATE POLICY "Users can manage own memory_events" ON public.memory_events
    FOR ALL
    USING (auth.uid() = user_id)
    WITH CHECK (auth.uid() = user_id);

-- Sync Conflicts policies
DROP POLICY IF EXISTS "Users can manage own sync_conflicts" ON public.sync_conflicts;
CREATE POLICY "Users can manage own sync_conflicts" ON public.sync_conflicts
    FOR ALL
    USING (auth.uid() = user_id)
    WITH CHECK (auth.uid() = user_id);

-- Derived Memories policies
DROP POLICY IF EXISTS "Users can manage own derived_memories" ON public.derived_memories;
CREATE POLICY "Users can manage own derived_memories" ON public.derived_memories
    FOR ALL
    USING (auth.uid() = user_id)
    WITH CHECK (auth.uid() = user_id);

-- Agent Tasks policies
DROP POLICY IF EXISTS "Users can manage own agent_tasks" ON public.agent_tasks;
CREATE POLICY "Users can manage own agent_tasks" ON public.agent_tasks
    FOR ALL
    USING (auth.uid() = user_id)
    WITH CHECK (auth.uid() = user_id);

-- Grant execute on search functions
GRANT EXECUTE ON FUNCTION public.search_memories_fts TO anon, authenticated, service_role;
GRANT EXECUTE ON FUNCTION public.search_memories_semantic TO anon, authenticated, service_role;
