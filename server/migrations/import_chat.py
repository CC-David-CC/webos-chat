"""Convert a consistent registered Chat snapshot in the caller's PostgreSQL transaction."""

import hashlib
import json
import re
from uuid import UUID

COLUMNS = {
    "profiles": "subject name folded",
    "friendships": "first second requester accepted",
    "conversations": "id",
    "direct_pairs": "first second conversation",
    "members": "conversation subject last_read",
    "departed_members": "conversation subject",
    "messages": "id conversation sender client_id text created",
    "updates": "subject revision",
}

# Direct membership is the two endpoints of its pair. A missing read fact is
# the original zero cursor, including for a member who has since departed.
EXPORT = {
    "profiles": 'SELECT subject,name FROM profile ORDER BY subject COLLATE "C"',
    "friendships": 'SELECT first_subject,second_subject,requester,accepted::integer FROM friendship ORDER BY first_subject COLLATE "C",second_subject COLLATE "C"',
    "conversations": "SELECT conversation::text FROM direct_pair ORDER BY conversation",
    "direct_pairs": 'SELECT first_subject,second_subject,conversation::text FROM direct_pair ORDER BY first_subject COLLATE "C",second_subject COLLATE "C"',
    "members": '''SELECT p.conversation::text,p.subject,coalesce(r.message_id,0)
                  FROM participant p LEFT JOIN read_position r USING(conversation,side)
                  ORDER BY p.conversation,p.subject COLLATE "C"''',
    "departed_members": '''SELECT p.conversation::text,p.subject FROM departure d JOIN participant p USING(conversation,side)
                           ORDER BY p.conversation,p.subject COLLATE "C"''',
    "messages": """SELECT m.id,m.conversation::text,p.subject,m.client_id::text,m.body,m.created
                   FROM message m JOIN participant p ON (m.conversation,m.sender_side)=(p.conversation,p.side) ORDER BY m.id""",
    "updates": 'SELECT subject,revision FROM revision ORDER BY subject COLLATE "C"',
}
KEYS = {
    "friendships": "first,second",
    "direct_pairs": "first,second",
    "members": "conversation,subject",
    "departed_members": "conversation,subject",
}


def check(condition, reason):
    if not condition:
        raise ValueError(reason)


def source_rows(source, name):
    columns = COLUMNS[name].split()
    return source.execute(f"SELECT {','.join(columns)} FROM {name} ORDER BY {KEYS.get(name, columns[0])}")


def validate_schema(source):
    tables = {
        name
        for (name,) in source.execute(
            "SELECT name FROM sqlite_schema WHERE type='table' AND name NOT GLOB 'sqlite_*'"
        )
    }
    check(tables == COLUMNS.keys(), "Unmapped or missing Chat relation")
    for name, fields in COLUMNS.items():
        check(
            [r[1] for r in source.execute(f"PRAGMA table_info({name})")] == fields.split(),
            "Unmapped source column in " + name,
        )
    check(source.execute("PRAGMA quick_check").fetchall() == [("ok",)], "Source integrity check failed")
    check(source.execute("PRAGMA foreign_key_check").fetchone() is None, "Unresolved source reference")


def fingerprint(source):
    digest = hashlib.sha256()
    counts = {}
    for name in COLUMNS:
        digest.update((name + "\n").encode())
        counts[name] = 0
        for row in source_rows(source, name):
            digest.update(json.dumps(row, ensure_ascii=True, separators=(",", ":")).encode() + b"\n")
            counts[name] += 1
    sequence = source.execute("SELECT seq FROM sqlite_sequence WHERE name='messages'").fetchall()
    check(len(sequence) <= 1, "Ambiguous message sequence")
    last = sequence[0][0] if sequence else 0
    maximum = source.execute("SELECT coalesce(max(id),0) FROM messages").fetchone()[0]
    check(type(last) is int and maximum <= last < 2**53, "Invalid message sequence")
    digest.update(f"message-counter:{last}".encode())
    return digest.digest(), counts, last


def compare(source, db, last):
    for name, query in EXPORT.items():
        original = iter(source_rows(source, name))
        with db.cursor(name="verify_" + name) as rows:
            rows.execute(query)
            for row in rows:
                if name == "profiles":
                    row = (*row, row[1].casefold())
                check(tuple(row) == next(original, None), "Reconstructed rows differ in " + name)
            check(next(original, None) is None, "Missing reconstructed row in " + name)
    check(
        db.execute("SELECT last_id FROM message_counter").fetchall() == [(last,)],
        "Incorrect message sequence",
    )


def transfer(source, db, *, origin, thumbprint):
    """Both connections require open transactions. Caller commits only on success."""
    check(source.in_transaction, "Open a read transaction on the private Chat snapshot")
    check(not db.autocommit, "Chat conversion requires a PostgreSQL transaction")
    db.execute("SELECT 1")
    with db.transaction():
        return _transfer(source, db, origin, thumbprint)


def _transfer(source, db, origin, thumbprint):
    validate_schema(source)
    digest, counts, last = fingerprint(source)
    db.execute("SET LOCAL search_path=pg_catalog,webos_chat,pg_temp")
    check(
        db.execute("SELECT origin,key_thumbprint FROM webos_identity.authority").fetchall()
        == [(origin, thumbprint)],
        "Wrong Chat issuer",
    )
    db.execute("SELECT pg_advisory_xact_lock(4835,1)")
    previous = db.execute("SELECT source_digest FROM legacy_import").fetchall()
    if previous:
        check(previous == [(digest,)], "A different Chat snapshot was already accepted")
    else:
        for table in (
            "profile",
            "friendship",
            "direct_pair",
            "read_position",
            "message",
            "departure",
            "revision",
            "retirement",
        ):
            check(
                not db.execute("SELECT EXISTS(TABLE " + table + ")").fetchone()[0], "Expected empty Chat data"
            )
        check(
            db.execute("SELECT last_id FROM message_counter").fetchall() == [(0,)], "Expected unused counter"
        )
        # Historic Chat subjects may outlive the login and its old username.
        for (subject,) in source.execute("""SELECT subject FROM profiles UNION SELECT subject FROM updates
                UNION SELECT first FROM friendships UNION SELECT second FROM friendships
                UNION SELECT subject FROM members"""):
            check(
                re.fullmatch(r"user:[0-9a-f-]{36}", subject) and str(UUID(subject[5:])) == subject[5:],
                "Invalid immutable Chat subject",
            )
            db.execute("INSERT INTO webos_identity.subject VALUES(%s) ON CONFLICT DO NOTHING", (subject,))
        with db.cursor() as cur:
            cur.executemany(
                "INSERT INTO profile VALUES(%s,%s)", source.execute("SELECT subject,name FROM profiles")
            )
            cur.executemany(
                "INSERT INTO friendship VALUES(%s,%s,%s,%s::integer::boolean)",
                source_rows(source, "friendships"),
            )
            cur.executemany(
                "INSERT INTO direct_pair VALUES(%s,%s,%s)",
                source.execute("SELECT conversation,first,second FROM direct_pairs"),
            )
            cur.executemany(
                """INSERT INTO message(id,conversation,sender_side,client_id,body,created)
                SELECT %s,conversation,side,%s,%s,%s FROM participant WHERE conversation=%s AND subject=%s""",
                source.execute("SELECT id,client_id,text,created,conversation,sender FROM messages"),
            )
            cur.executemany(
                """INSERT INTO read_position SELECT conversation,side,%s FROM participant
                WHERE conversation=%s AND subject=%s""",
                source.execute("SELECT last_read,conversation,subject FROM members WHERE last_read<>0"),
            )
            cur.executemany(
                """INSERT INTO departure SELECT conversation,side FROM participant WHERE conversation=%s AND subject=%s""",
                source_rows(source, "departed_members"),
            )
            cur.executemany("INSERT INTO revision VALUES(%s,%s)", source_rows(source, "updates"))
        db.execute("UPDATE message_counter SET last_id=%s", (last,))
    compare(source, db, last)
    if not previous:
        db.execute("INSERT INTO legacy_import VALUES(true,%s)", (digest,))
    return {"sourceTables": counts, "lastMessageId": last, "reconstructed": True, "repeat": bool(previous)}
