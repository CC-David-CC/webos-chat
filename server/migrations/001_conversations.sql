BEGIN;
CREATE SCHEMA webos_chat;
SET LOCAL search_path=webos_chat,pg_catalog;
CREATE TABLE profile (
    subject text PRIMARY KEY REFERENCES webos_identity.subject,
    name text NOT NULL CHECK(char_length(name) BETWEEN 1 AND 64)
);
CREATE TABLE friendship (
    first_subject text NOT NULL REFERENCES webos_identity.subject,
    second_subject text NOT NULL REFERENCES webos_identity.subject,
    requester text NOT NULL CHECK(requester IN (first_subject,second_subject)),
    accepted boolean NOT NULL,
    PRIMARY KEY(first_subject,second_subject),
    CHECK(first_subject COLLATE "C" < second_subject COLLATE "C")
);
CREATE INDEX ON friendship(second_subject);
CREATE TABLE direct_pair (
    conversation uuid PRIMARY KEY,
    first_subject text NOT NULL REFERENCES webos_identity.subject,
    second_subject text NOT NULL REFERENCES webos_identity.subject,
    UNIQUE(first_subject,second_subject),
    CHECK(first_subject COLLATE "C" < second_subject COLLATE "C")
);
CREATE INDEX ON direct_pair(second_subject);
CREATE VIEW participant AS
    SELECT conversation,1::smallint AS side,first_subject AS subject FROM direct_pair
    UNION ALL SELECT conversation,2::smallint,second_subject FROM direct_pair;
CREATE TABLE message (
    id bigint PRIMARY KEY CHECK(id BETWEEN 1 AND 9007199254740991),
    conversation uuid NOT NULL REFERENCES direct_pair ON DELETE CASCADE,
    sender_side smallint NOT NULL CHECK(sender_side IN (1,2)),
    client_id uuid NOT NULL,
    body text NOT NULL CHECK(char_length(body) BETWEEN 1 AND 4000),
    created bigint NOT NULL,
    UNIQUE(conversation,sender_side,client_id),
    UNIQUE(conversation,id)
);
CREATE TABLE read_position (
    conversation uuid NOT NULL,
    side smallint NOT NULL CHECK(side IN (1,2)),
    message_id bigint NOT NULL,
    PRIMARY KEY(conversation,side),
    FOREIGN KEY(conversation,message_id) REFERENCES message(conversation,id) ON DELETE CASCADE
);
CREATE TABLE departure (
    conversation uuid NOT NULL REFERENCES direct_pair ON DELETE CASCADE,
    side smallint NOT NULL CHECK(side IN (1,2)),
    PRIMARY KEY(conversation,side)
);
CREATE TABLE revision (
    subject text PRIMARY KEY REFERENCES webos_identity.subject,
    revision bigint NOT NULL CHECK(revision BETWEEN 1 AND 9007199254740991)
);
-- A deleted final transcript must never make its numeric message IDs reusable.
CREATE TABLE message_counter (
    singleton boolean PRIMARY KEY CHECK(singleton),
    last_id bigint NOT NULL CHECK(last_id BETWEEN 0 AND 9007199254740991)
);
INSERT INTO message_counter VALUES(true,0);
CREATE TABLE legacy_import (
    singleton boolean PRIMARY KEY CHECK(singleton),
    source_digest bytea NOT NULL CHECK(octet_length(source_digest)=32)
);
CREATE TABLE retirement (
    subject text PRIMARY KEY REFERENCES webos_identity.subject
);
ALTER TABLE message ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON SCHEMA webos_chat FROM PUBLIC;
COMMIT;
