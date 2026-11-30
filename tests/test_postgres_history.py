"""Use a disposable QA database with the Chat migrations and role grants installed."""

import os
import secrets
import sqlite3
import time
import unittest
from contextlib import contextmanager
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from uuid import uuid4

from server.chat import SCHEMA

spec = spec_from_file_location(
    "chat_conversion", Path(__file__).resolve().parents[1] / "server/migrations/import_chat.py"
)
conversion = module_from_spec(spec)
spec.loader.exec_module(conversion)


@unittest.skipUnless(
    os.environ.get("WEBOS_CHAT_TEST_DSN"), "set WEBOS_CHAT_TEST_DSN to a disposable QA database"
)
class HistoryConversion(unittest.TestCase):
    def setUp(self):
        import psycopg

        self.pg = psycopg
        self.db = psycopg.connect(os.environ["WEBOS_CHAT_TEST_DSN"])
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.assertTrue(self.one("SELECT current_database()").startswith("webos_qa_"))
        self.authority = dict(
            zip(
                ("origin", "thumbprint"),
                self.db.execute("SELECT origin,key_thumbprint FROM webos_identity.authority").fetchone(),
            )
        )
        self.people = sorted("user:" + str(uuid4()) for _ in range(3))
        self.sids = {}
        for person in self.people:
            name = "chat" + secrets.token_hex(8)
            self.db.execute(
                "INSERT INTO webos_identity.account(subject,username,password_hash,created) VALUES(%s,%s,'fixture',0)",
                (person, name),
            )
            sid = uuid4()
            self.sids[person] = sid
            self.db.execute(
                "INSERT INTO webos_identity.registered_session VALUES(%s,%s,%s,0,%s,%s,%s)",
                (secrets.token_urlsafe(32), sid, person, int(time.time()) + 3600, "x" * 43, "y" * 43),
            )
        self.alex, self.bea, self.cam = self.people
        self.thread = str(uuid4())
        self.source = sqlite3.connect(":memory:")
        self.addCleanup(self.source.close)
        self.source.executescript(SCHEMA)
        self.source.execute("PRAGMA foreign_keys=ON")
        self.source.execute("INSERT INTO profiles VALUES(?,?,?)", (self.bea, "Straße", "strasse"))
        self.source.execute("INSERT INTO friendships VALUES(?,?,?,1)", (self.alex, self.bea, self.bea))
        self.source.execute("INSERT INTO conversations VALUES(?)", (self.thread,))
        self.source.execute("INSERT INTO direct_pairs VALUES(?,?,?)", (self.alex, self.bea, self.thread))
        self.source.executemany(
            "INSERT INTO members VALUES(?,?,0)", ((self.thread, p) for p in (self.alex, self.bea))
        )
        for i in range(55):
            self.source.execute(
                "INSERT INTO messages(conversation,sender,client_id,text,created) VALUES(?,?,?,?,?)",
                (self.thread, self.people[i % 2], str(uuid4()), f"Fictional line {i + 1}", i),
            )
        self.source.execute("DELETE FROM messages WHERE id=55")
        self.source.execute("UPDATE members SET last_read=11 WHERE subject=?", (self.bea,))
        self.source.executemany("INSERT INTO updates VALUES(?,1)", ((p,) for p in self.people[:2]))
        self.source.commit()
        self.source.execute("BEGIN")

    def one(self, sql, args=()):
        return self.db.execute(sql, args).fetchone()[0]

    @contextmanager
    def role(self, name):
        assert name in ("webos_qa_chat", "webos_qa_renewal")
        with self.db.transaction():
            self.db.execute("SET LOCAL ROLE " + name)
            yield
            self.db.execute("RESET ROLE")

    def history(self, person, after=0, before=0, sid=None):
        with self.role("webos_qa_chat"):
            return self.one(
                "SELECT webos_chat.history(%s,%s,%s,%s,%s)",
                (person, sid or self.sids[person], self.thread, after, before),
            )

    def retire(self, person):
        with self.role("webos_qa_renewal"):
            self.one("SELECT webos_chat.retire_account(%s)", (person,))

    def queue(self, person):
        self.db.execute(
            "UPDATE webos_identity.account SET disabled=true,generation=generation+1 WHERE subject=%s",
            (person,),
        )
        self.db.execute("INSERT INTO webos_management.am_retiring VALUES(%s)", (person,))

    def test_reconstruction_roles_paging_and_departure(self):
        initial = conversion.transfer(self.source, self.db, **self.authority)
        self.assertTrue(initial["reconstructed"])
        self.assertEqual(initial["lastMessageId"], 55)
        self.assertTrue(conversion.transfer(self.source, self.db, **self.authority)["repeat"])
        page = self.history(self.alex)
        self.assertEqual([m["id"] for m in page["messages"]], list(range(5, 55)))
        self.assertTrue(page["more"])
        self.assertEqual([m["id"] for m in self.history(self.bea, before=5)["messages"]], list(range(1, 5)))
        self.assertEqual([m["id"] for m in self.history(self.bea, after=2)["messages"]], list(range(3, 53)))
        for person, sid in [(self.cam, self.sids[self.cam]), (self.alex, self.sids[self.cam])]:
            with self.assertRaises(self.pg.errors.InsufficientPrivilege):
                self.history(person, sid=sid)
        for role in ("webos_qa_chat", "webos_qa_renewal"):
            with self.assertRaises(self.pg.errors.InsufficientPrivilege), self.role(role):
                self.one("SELECT body FROM webos_chat.message LIMIT 1")
        with self.assertRaises(self.pg.errors.InsufficientPrivilege):
            self.retire(self.bea)
        self.queue(self.bea)
        self.retire(self.bea)
        survivor_revision = self.one(
            "SELECT revision FROM webos_chat.revision WHERE subject=%s", (self.alex,)
        )
        self.retire(self.bea)
        self.assertEqual(
            survivor_revision,
            self.one("SELECT revision FROM webos_chat.revision WHERE subject=%s", (self.alex,)),
        )
        self.assertEqual(self.history(self.alex), page)
        with self.assertRaises(self.pg.errors.InsufficientPrivilege):
            self.history(self.bea)
        self.assertEqual(self.one("SELECT count(*) FROM webos_chat.profile"), 0)
        self.assertEqual(self.one("SELECT count(*) FROM webos_chat.friendship"), 0)
        self.queue(self.alex)
        self.retire(self.alex)
        self.assertEqual(self.one("SELECT count(*) FROM webos_chat.message"), 0)
        self.assertEqual(self.one("SELECT count(*) FROM webos_chat.read_position"), 0)
        self.assertEqual(self.one("SELECT last_id FROM webos_chat.message_counter"), 55)

    def test_rejects_unreconstructable_source_and_changed_snapshot(self):
        self.source.execute("INSERT INTO members VALUES(?,?,0)", (self.thread, self.cam))
        with self.assertRaisesRegex(ValueError, "(differ|Missing reconstructed)"), self.db.transaction():
            conversion.transfer(self.source, self.db, **self.authority)
        self.assertEqual(self.one("SELECT count(*) FROM webos_chat.message"), 0)
        self.source.execute("DELETE FROM members WHERE subject=?", (self.cam,))
        with self.assertRaisesRegex(ValueError, "Wrong Chat issuer"), self.db.transaction():
            conversion.transfer(self.source, self.db, origin=self.authority["origin"], thumbprint="x" * 43)
        conversion.transfer(self.source, self.db, **self.authority)
        self.source.execute("UPDATE messages SET text='Changed fixture' WHERE id=1")
        with self.assertRaisesRegex(ValueError, "different Chat snapshot"), self.db.transaction():
            conversion.transfer(self.source, self.db, **self.authority)
        self.assertEqual(self.history(self.alex, before=2)["messages"][0]["text"], "Fictional line 1")

    def test_registered_commands_notifications_retries_and_archived_read(self):
        def command(function, actor, *args):
            with self.role("webos_qa_chat"):
                placeholders = ",".join(["%s"] * (len(args) + 2))
                return self.one(
                    "SELECT webos_chat." + function + "(" + placeholders + ")",
                    (actor, self.sids[actor], *args),
                )

        command("display_name", self.bea, "Straße Σς")
        for query in ("STRASSE", "σσ"):
            self.assertEqual(command("search", self.alex, query)["people"][0]["subject"], self.bea)
        command("contact_command", self.alex, self.bea, "friend-request")
        self.assertEqual(command("snapshot", self.bea)["contacts"][0]["relationship"], "received")
        with self.assertRaises(self.pg.errors.InsufficientPrivilege):
            command("contact_command", self.alex, self.bea, "friend-accept")
        command("contact_command", self.bea, self.alex, "friend-accept")
        thread = command("contact_command", self.alex, self.bea, "direct")["id"]
        self.assertEqual(command("contact_command", self.bea, self.alex, "direct")["id"], thread)
        before = command("state", self.bea)
        token = str(uuid4())
        first = command("send_message", self.alex, thread, token, "Fictional delivery")
        self.assertEqual(command("send_message", self.alex, thread, token, "Fictional delivery"), first)
        with self.assertRaises(self.pg.errors.InvalidParameterValue):
            command("send_message", self.alex, thread, token, "Fictional amendment")
        after = command("state", self.bea)
        self.assertEqual(after, {"peers": [self.alex], "revision": before["revision"] + 1})
        with self.assertRaises(self.pg.errors.InsufficientPrivilege):
            command("send_message", self.cam, thread, token, "Unassigned")
        self.assertTrue(command("snapshot", self.bea)["conversations"][0]["unread"])
        command("mark_read", self.bea, thread, first["id"])
        self.assertFalse(command("snapshot", self.bea)["conversations"][0]["unread"])
        command("contact_command", self.bea, self.alex, "friend-remove")
        with self.assertRaises(self.pg.errors.InsufficientPrivilege):
            command("send_message", self.alex, thread, str(uuid4()), "Outside friendship")
        self.queue(self.alex)
        with self.role("webos_qa_renewal"):
            self.assertIn(
                (self.alex,), self.db.execute("SELECT * FROM webos_chat.pending_retirements()").fetchall()
            )
        self.retire(self.alex)
        with self.role("webos_qa_renewal"):
            self.assertNotIn(
                (self.alex,), self.db.execute("SELECT * FROM webos_chat.pending_retirements()").fetchall()
            )
        self.assertEqual(
            command("snapshot", self.bea)["conversations"][0]["peer"]["displayName"], "Former member"
        )
        with self.assertRaisesRegex(self.pg.errors.InsufficientPrivilege, "read-only"):
            command("send_message", self.bea, thread, str(uuid4()), "Archived")
        with self.assertRaises(self.pg.errors.InsufficientPrivilege):
            command("state", self.alex)
