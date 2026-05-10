-- ============================================
-- Memory Bridge Hub Migration v3
-- Adds task queue, realtime publications, and
-- additional indexes missing from v1/v2.
-- ============================================

-- ----------------------------------------------
-- 1. Agent tasks table
-- ----------------------------------------------
CREATE TABLE IF NOT EXISTS public.agent_tasks (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id UUID NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
    agent_name TEXT NOT NULL,
    task_type TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'running', 'complete', 'failed', 'cancelled')),
    priority INTEGER NOT NULL DEFAULT 0,
    input JSONB NOT NULL DEFAULT '{}'::JSONB,
    output JSONB,
    error TEXT,
    max_retries INTEGER NOT NULL DEFAULT 3,
    retry_count INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    started_at TIMESTAMPTZ,
    completed_at TIMESTAMPTZ
);

-- ----------------------------------------------
-- 2. Task indexes
-- ----------------------------------------------
CREATE INDEX IF NOT EXISTS idx_agent_tasks_user_id
    ON public.agent_tasks(user_id);

CREATE INDEX IF NOT EXISTS idx_agent_tasks_agent_status
    ON public.agent_tasks(user_id, agent_name, status);

CREATE INDEX IF NOT EXISTS idx_agent_tasks_pending
    ON public.agent_tasks(user_id, status, priority DESC, created_at ASC)
    WHERE status = 'pending';

CREATE INDEX IF NOT EXISTS idx_agent_tasks_running
    ON public.agent_tasks(user_id, status, started_at ASC)
    WHERE status = 'running';

-- ----------------------------------------------
-- 3. claim_next_task RPC (agent-specific, not ignoring agent)
-- ----------------------------------------------
CREATE OR REPLACE FUNCTION public.claim_next_task(
    p_user_id UUID,
    p_agent_name TEXT,
    p_task_type TEXT DEFAULT NULL
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
    claimed_id UUID;
    claimed_agent TEXT;
    claimed_type TEXT;
    claimed_input JSONB;
    claimed_priority INTEGER;
    claimed_max_retries INTEGER;
    claimed_retry_count INTEGER;
BEGIN
    -- Find and lock the highest-priority pending task for this agent
    SELECT t.id, t.agent_name, t.task_type, t.input
    INTO claimed_id, claimed_agent, claimed_type, claimed_input
    FROM public.agent_tasks t
    WHERE t.user_id = p_user_id
      AND t.status = 'pending'
      AND t.agent_name = p_agent_name
      AND (p_task_type IS NULL OR t.task_type = p_task_type)
    ORDER BY t.priority DESC, t.created_at ASC
    LIMIT 1
    FOR UPDATE SKIP LOCKED;

    IF claimed_id IS NULL THEN
        RETURN NULL;
    END IF;

    -- Mark as running and record start time
    UPDATE public.agent_tasks
    SET status = 'running',
        started_at = NOW(),
        retry_count = retry_count + 1
    WHERE id = claimed_id;

    -- Re-read to capture post-update metadata (priority, max_retries, retry_count after increment)
    SELECT t.priority, t.max_retries, t.retry_count
    INTO claimed_priority, claimed_max_retries, claimed_retry_count
    FROM public.agent_tasks t WHERE t.id = claimed_id;

    RETURN jsonb_build_object(
        'task_id', claimed_id,
        'agent_name', claimed_agent,
        'task_type', claimed_type,
        'input_data', claimed_input,
        'priority', claimed_priority,
        'max_retries', claimed_max_retries,
        'retry_count', claimed_retry_count,
        'claimed_at', NOW()
    );
END;
$$;

-- ----------------------------------------------
-- 4. Complete/fail task RPCs
-- ----------------------------------------------
CREATE OR REPLACE FUNCTION public.complete_task(
    p_task_id UUID,
    p_output JSONB DEFAULT NULL
)
RETURNS BOOLEAN
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
BEGIN
    UPDATE public.agent_tasks
    SET status = 'complete',
        output = p_output,
        completed_at = NOW()
    WHERE id = p_task_id
      AND status = 'running';

    RETURN FOUND;
END;
$$;

CREATE OR REPLACE FUNCTION public.fail_task(
    p_task_id UUID,
    p_error TEXT DEFAULT NULL
)
RETURNS BOOLEAN
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
BEGIN
    UPDATE public.agent_tasks
    SET status = 'failed',
        error = p_error,
        completed_at = NOW()
    WHERE id = p_task_id
      AND status = 'running';

    RETURN FOUND;
END;
$$;

-- ----------------------------------------------
-- 5. Realtime publications
-- ----------------------------------------------
ALTER PUBLICATION supabase_realtime ADD TABLE public.memories;
ALTER PUBLICATION supabase_realtime ADD TABLE public.agent_tasks;
ALTER PUBLICATION supabase_realtime ADD TABLE public.sync_conflicts;
ALTER PUBLICATION supabase_realtime ADD TABLE public.memory_events;
