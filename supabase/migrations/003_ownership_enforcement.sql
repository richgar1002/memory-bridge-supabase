-- ============================================
-- Memory Bridge Hub Migration v4
-- Adds ownership consistency enforcement via
-- triggers so sync_links/memory_events/sync_conflicts
-- records cannot point across user boundaries.
-- ============================================

-- ----------------------------------------------
-- 1. Enforce memory_events.user_id matches memory user
-- ----------------------------------------------
CREATE OR REPLACE FUNCTION public.enforce_memory_event_ownership()
RETURNS TRIGGER
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
    mem_user UUID;
BEGIN
    SELECT user_id INTO mem_user FROM public.memories WHERE id = NEW.memory_id LIMIT 1;
    IF mem_user IS NULL THEN
        RETURN NEW; -- memory_id may be null; skip check
    END IF;
    IF NEW.user_id != mem_user THEN
        RAISE EXCEPTION 'memory_events.user_id (%) does not match memory user (%)', NEW.user_id, mem_user
            USING ERRCODE = 'foreign_key_violation';
    END IF;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_memory_events_ownership ON public.memory_events;
CREATE TRIGGER trg_memory_events_ownership
    BEFORE INSERT OR UPDATE ON public.memory_events
    FOR EACH ROW
    EXECUTE FUNCTION public.enforce_memory_event_ownership();

-- ----------------------------------------------
-- 2. Enforce sync_conflicts.user_id matches memory user
-- ----------------------------------------------
CREATE OR REPLACE FUNCTION public.enforce_sync_conflict_ownership()
RETURNS TRIGGER
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
    mem_user UUID;
BEGIN
    SELECT user_id INTO mem_user FROM public.memories WHERE id = NEW.memory_id LIMIT 1;
    IF mem_user IS NULL THEN
        RETURN NEW;
    END IF;
    IF NEW.user_id != mem_user THEN
        RAISE EXCEPTION 'sync_conflicts.user_id (%) does not match memory user (%)', NEW.user_id, mem_user
            USING ERRCODE = 'foreign_key_violation';
    END IF;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_sync_conflicts_ownership ON public.sync_conflicts;
CREATE TRIGGER trg_sync_conflicts_ownership
    BEFORE INSERT OR UPDATE ON public.sync_conflicts
    FOR EACH ROW
    EXECUTE FUNCTION public.enforce_sync_conflict_ownership();

-- ----------------------------------------------
-- 3. Enforce sync_links.user_id matches memory user
-- ----------------------------------------------
CREATE OR REPLACE FUNCTION public.enforce_sync_link_ownership()
RETURNS TRIGGER
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
    mem_user UUID;
BEGIN
    SELECT user_id INTO mem_user FROM public.memories WHERE id = NEW.memory_id LIMIT 1;
    IF mem_user IS NULL THEN
        RAISE EXCEPTION 'sync_link references unknown memory_id %', NEW.memory_id
            USING ERRCODE = 'foreign_key_violation';
    END IF;
    IF NEW.user_id != mem_user THEN
        RAISE EXCEPTION 'sync_links.user_id (%) does not match memory user (%)', NEW.user_id, mem_user
            USING ERRCODE = 'foreign_key_violation';
    END IF;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_sync_links_ownership ON public.sync_links;
CREATE TRIGGER trg_sync_links_ownership
    BEFORE INSERT OR UPDATE ON public.sync_links
    FOR EACH ROW
    EXECUTE FUNCTION public.enforce_sync_link_ownership();
