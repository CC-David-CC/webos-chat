BEGIN;
-- Only the gateway knows the active session id. Account deletion, revocation and
-- generation changes are ordered against reads for the duration of the command.
CREATE FUNCTION webos_chat.lock_session(actor text,session_id uuid) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
BEGIN
    PERFORM FROM webos_identity.registered_session s JOIN webos_identity.account a USING(subject)
    WHERE s.sid=session_id AND s.subject=actor AND NOT a.disabled
      AND s.account_generation=a.generation AND s.deadline>extract(epoch FROM clock_timestamp())
    FOR SHARE OF a,s;
    IF NOT FOUND THEN RAISE EXCEPTION 'Sign in to use Chat.' USING ERRCODE='42501'; END IF;
END $$;

CREATE FUNCTION webos_chat.history(actor text,session_id uuid,thread uuid,after_id bigint,before_id bigint)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,webos_chat,pg_temp AS $$
DECLARE page jsonb; more boolean;
BEGIN
    PERFORM lock_session(actor,session_id);
    IF after_id IS NULL OR before_id IS NULL OR after_id NOT BETWEEN 0 AND 9007199254740991
      OR before_id NOT BETWEEN 0 AND 9007199254740991 OR (before_id>0 AND after_id>0) THEN
        RAISE EXCEPTION 'Invalid message position.' USING ERRCODE='22023';
    END IF;
    IF NOT EXISTS(
        SELECT FROM participant own JOIN participant peer ON peer.conversation=own.conversation AND peer.side<>own.side
        LEFT JOIN departure gone ON (gone.conversation,gone.side)=(peer.conversation,peer.side)
        LEFT JOIN webos_identity.account a ON a.subject=peer.subject AND NOT a.disabled
        WHERE own.conversation=thread AND own.subject=actor AND (gone.side IS NOT NULL OR a.subject IS NOT NULL)
          AND NOT EXISTS(SELECT FROM departure d WHERE (d.conversation,d.side)=(own.conversation,own.side))
    ) THEN RAISE EXCEPTION 'This conversation is unavailable.' USING ERRCODE='42501'; END IF;
    WITH limited AS (
        SELECT m.id,p.subject AS sender,m.body AS text,m.created
        FROM message m JOIN participant p ON (p.conversation,p.side)=(m.conversation,m.sender_side)
        WHERE m.conversation=thread AND m.id>after_id AND (before_id=0 OR m.id<before_id)
        ORDER BY CASE WHEN after_id>0 THEN m.id ELSE -m.id END LIMIT 51
    ), visible AS (
        SELECT * FROM limited ORDER BY CASE WHEN after_id>0 THEN id ELSE -id END LIMIT 50
    )
    SELECT coalesce(jsonb_agg(to_jsonb(v) ORDER BY v.id),'[]'),(SELECT count(*)>50 FROM limited)
      INTO page,more FROM visible v;
    RETURN jsonb_build_object('messages',page,'more',more);
END $$;

CREATE FUNCTION webos_chat.retire_account(actor text) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,webos_chat,pg_temp AS $$
BEGIN
    IF EXISTS(SELECT FROM retirement WHERE subject=actor) THEN RETURN; END IF;
    PERFORM FROM webos_identity.account a JOIN webos_management.am_retiring r USING(subject)
        WHERE a.subject=actor AND a.disabled FOR UPDATE OF a;
    IF NOT FOUND THEN RAISE EXCEPTION 'Account is not queued for retirement.' USING ERRCODE='42501'; END IF;
    -- The command writer and retirement worker share this transaction lock.
    PERFORM pg_advisory_xact_lock(4835,1);
    INSERT INTO retirement VALUES(actor) ON CONFLICT DO NOTHING;
    IF NOT FOUND THEN RETURN; END IF;
    WITH peers AS (
        SELECT CASE WHEN first_subject=actor THEN second_subject ELSE first_subject END AS subject
          FROM friendship WHERE actor IN (first_subject,second_subject)
        UNION SELECT p.subject FROM participant own JOIN participant p USING(conversation)
          WHERE own.subject=actor AND p.side<>own.side AND NOT EXISTS
          (SELECT FROM departure d WHERE (d.conversation,d.side)=(p.conversation,p.side))
    )
    INSERT INTO revision SELECT subject,1 FROM peers
        ON CONFLICT(subject) DO UPDATE SET revision=revision.revision+1;
    INSERT INTO departure SELECT conversation,side FROM participant WHERE subject=actor ON CONFLICT DO NOTHING;
    DELETE FROM direct_pair c WHERE actor IN (first_subject,second_subject)
        AND (SELECT count(*) FROM departure d WHERE d.conversation=c.conversation)=2;
    DELETE FROM friendship WHERE actor IN (first_subject,second_subject);
    DELETE FROM profile WHERE subject=actor;
    DELETE FROM revision WHERE subject=actor;
END $$;
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA webos_chat FROM PUBLIC;
COMMIT;
