BEGIN;
CREATE FUNCTION webos_chat.touch(subjects text[]) RETURNS void
LANGUAGE sql SET search_path=pg_catalog,webos_chat,pg_temp AS $$
    INSERT INTO revision SELECT DISTINCT s,1 FROM unnest(subjects) s
        WHERE NOT EXISTS(SELECT FROM retirement r WHERE r.subject=s)
    ON CONFLICT(subject) DO UPDATE SET revision=revision.revision+1
$$;
CREATE FUNCTION webos_chat.display_name(actor text,session_id uuid,new_name text) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,webos_chat,pg_temp AS $$
BEGIN
    PERFORM lock_session(actor,session_id);
    PERFORM pg_advisory_xact_lock(4835,1);
    IF new_name IS NULL OR char_length(new_name)>64 OR new_name ~ '[[:cntrl:]]' THEN
        RAISE EXCEPTION 'Use up to 64 printable characters for a display name.' USING ERRCODE='22023';
    END IF;
    IF new_name='' THEN DELETE FROM profile WHERE subject=actor;
    ELSE INSERT INTO profile VALUES(actor,new_name) ON CONFLICT(subject) DO UPDATE SET name=excluded.name; END IF;
    PERFORM touch(array_append(ARRAY(SELECT related(actor)),actor));
    RETURN '{"ok":true}';
END $$;

CREATE FUNCTION webos_chat.contact_command(actor text,session_id uuid,other text,action text) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,webos_chat,pg_temp AS $$
DECLARE
    first_id text:=least(actor COLLATE "C",other COLLATE "C");
    second_id text:=greatest(actor COLLATE "C",other COLLATE "C");
    link friendship%ROWTYPE; id uuid;
BEGIN
    -- Lock both accounts in a stable order before taking the writer lock.
    PERFORM FROM webos_identity.account WHERE subject IN (actor,other) ORDER BY subject FOR SHARE;
    PERFORM lock_session(actor,session_id);
    IF other IS NULL OR actor=other OR NOT EXISTS(SELECT FROM people WHERE subject=other) THEN
        RAISE EXCEPTION 'This Chat account is unavailable.' USING ERRCODE='42501';
    END IF;
    PERFORM pg_advisory_xact_lock(4835,1);
    SELECT * INTO link FROM friendship WHERE first_subject=first_id AND second_subject=second_id;
    CASE action
    WHEN 'friend-request' THEN
        IF FOUND THEN RETURN '{"ok":true}'; END IF;
        IF EXISTS(SELECT FROM contact WHERE owner IN (actor,other) GROUP BY owner HAVING count(*)>=200) THEN
            RAISE EXCEPTION 'This account’s friend list is full.' USING ERRCODE='22023';
        END IF;
        INSERT INTO friendship VALUES(first_id,second_id,actor,false);
    WHEN 'friend-accept' THEN
        IF link.requester IS DISTINCT FROM other THEN RAISE EXCEPTION 'This friend request is unavailable.' USING ERRCODE='42501'; END IF;
        IF link.accepted THEN RETURN '{"ok":true}'; END IF;
        UPDATE friendship SET accepted=true WHERE first_subject=first_id AND second_subject=second_id;
    WHEN 'friend-remove' THEN
        DELETE FROM friendship WHERE first_subject=first_id AND second_subject=second_id;
    WHEN 'direct' THEN
        IF link.accepted IS DISTINCT FROM true THEN RAISE EXCEPTION 'You can send direct messages to accepted friends.' USING ERRCODE='42501'; END IF;
        SELECT conversation INTO id FROM direct_pair WHERE first_subject=first_id AND second_subject=second_id;
        IF id IS NULL THEN
            IF EXISTS(SELECT FROM participant WHERE subject IN (actor,other) GROUP BY subject HAVING count(*)>=500) THEN
                RAISE EXCEPTION 'This account’s conversation list is full.' USING ERRCODE='22023';
            END IF;
            id:=gen_random_uuid();
            INSERT INTO direct_pair VALUES(id,first_id,second_id);
            PERFORM touch(ARRAY[actor,other]);
        END IF;
        RETURN jsonb_build_object('id',id);
    ELSE RAISE EXCEPTION 'Chat operation unavailable.' USING ERRCODE='22023';
    END CASE;
    PERFORM touch(ARRAY[actor,other]);
    RETURN '{"ok":true}';
END $$;

CREATE FUNCTION webos_chat.send_message(actor text,session_id uuid,thread_id uuid,retry_id uuid,body_text text)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,webos_chat,pg_temp AS $$
DECLARE member thread%ROWTYPE; existing message%ROWTYPE; next_id bigint;
BEGIN
    PERFORM lock_session(actor,session_id);
    PERFORM pg_advisory_xact_lock(4835,1);
    SELECT * INTO member FROM thread WHERE owner=actor AND conversation=thread_id;
    IF NOT FOUND THEN RAISE EXCEPTION 'This conversation is unavailable.' USING ERRCODE='42501'; END IF;
    IF member.archived THEN RAISE EXCEPTION 'This conversation is read-only.' USING ERRCODE='42501'; END IF;
    IF NOT EXISTS(SELECT FROM contact WHERE owner=actor AND peer=member.peer AND accepted) THEN
        RAISE EXCEPTION 'You can send direct messages to accepted friends.' USING ERRCODE='42501';
    END IF;
    IF retry_id IS NULL OR body_text IS NULL OR char_length(body_text) NOT BETWEEN 1 AND 4000 OR btrim(body_text)='' THEN
        RAISE EXCEPTION 'Use 1 to 4000 characters for a message.' USING ERRCODE='22023';
    END IF;
    SELECT * INTO existing FROM message WHERE conversation=thread_id AND sender_side=member.side AND client_id=retry_id;
    IF FOUND THEN
        IF existing.body<>body_text THEN RAISE EXCEPTION 'Compose a new message before changing a retry.' USING ERRCODE='22023'; END IF;
        RETURN jsonb_build_object('id',existing.id);
    END IF;
    UPDATE message_counter SET last_id=last_id+1 WHERE singleton RETURNING last_id INTO STRICT next_id;
    INSERT INTO message VALUES(next_id,thread_id,member.side,retry_id,body_text,floor(extract(epoch FROM clock_timestamp())));
    PERFORM touch(ARRAY[actor,member.peer]);
    RETURN jsonb_build_object('id',next_id);
END $$;

CREATE FUNCTION webos_chat.mark_read(actor text,session_id uuid,thread_id uuid,target_id bigint)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,webos_chat,pg_temp AS $$
DECLARE own_side smallint;
BEGIN
    PERFORM lock_session(actor,session_id);
    PERFORM pg_advisory_xact_lock(4835,1);
    SELECT side INTO own_side FROM thread WHERE owner=actor AND conversation=thread_id;
    IF NOT FOUND THEN RAISE EXCEPTION 'This conversation is unavailable.' USING ERRCODE='42501'; END IF;
    IF NOT EXISTS(SELECT FROM message WHERE conversation=thread_id AND id=target_id) THEN
        RAISE EXCEPTION 'This message is unavailable.' USING ERRCODE='42501';
    END IF;
    INSERT INTO read_position VALUES(thread_id,own_side,target_id) ON CONFLICT(conversation,side)
        DO UPDATE SET message_id=excluded.message_id WHERE read_position.message_id<excluded.message_id;
    IF FOUND THEN PERFORM touch(ARRAY[actor]); END IF;
    RETURN '{"ok":true}';
END $$;
CREATE FUNCTION webos_chat.authority() RETURNS TABLE(origin text,key_thumbprint text,source_digest bytea)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
    SELECT a.origin,a.key_thumbprint,i.source_digest FROM webos_identity.authority a LEFT JOIN webos_chat.legacy_import i ON i.singleton
$$;
REVOKE ALL ON FUNCTION webos_chat.touch(text[]),webos_chat.display_name(text,uuid,text),webos_chat.authority(),
    webos_chat.contact_command(text,uuid,text,text),webos_chat.send_message(text,uuid,uuid,uuid,text),
    webos_chat.mark_read(text,uuid,uuid,bigint) FROM PUBLIC;
COMMIT;
