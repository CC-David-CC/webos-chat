"""PostgreSQL adapter for the registered desktop Chat and its revision stream."""

import time
from contextlib import contextmanager

import psycopg
from webos_accounts import jose
from webos_storage.policy import Denied

from .chat import OPERATIONS, cursor, identifier


class PostgresChatStore:
    def __init__(self, service, issuer, expected_digest):
        self.service = service
        with issuer.transaction() as db:
            identity = db.execute(
                "SELECT current_database(),inet_server_addr(),inet_server_port()"
            ).fetchone()
        with self.connection() as db:
            binding = db.execute("""SELECT current_database(),inet_server_addr(),inet_server_port(),
                origin,key_thumbprint,encode(source_digest,'hex') FROM webos_chat.authority()""").fetchall()
            scope = db.execute("""SELECT rolcanlogin AND NOT (rolsuper OR rolbypassrls OR rolcreaterole OR rolcreatedb),
                has_function_privilege('webos_chat.send_message(text,uuid,uuid,uuid,text)','EXECUTE'),
                has_function_privilege('webos_chat.retire_account(text)','EXECUTE'),
                has_table_privilege('webos_chat.message','SELECT,INSERT,UPDATE,DELETE'),
                has_table_privilege('webos_chat.friendship','INSERT,UPDATE,DELETE')
                FROM pg_roles WHERE rolname=current_user""").fetchone()
        if binding != [(*identity, issuer.c.origin, jose.thumbprint(issuer.jwk), expected_digest)]:
            raise ValueError("Use the Chat database and checkpoint bound to this gateway")
        if scope != (True, True, False, False, False):
            raise ValueError("Configure the restricted registered Chat service")

    @contextmanager
    def connection(self):
        try:
            with psycopg.connect(
                service=self.service,
                connect_timeout=4,
                options="-c search_path=pg_catalog -c lock_timeout=4000 -c statement_timeout=10000",
            ) as db:
                yield db
        except (psycopg.errors.InsufficientPrivilege, psycopg.errors.InvalidParameterValue) as exc:
            raise Denied(exc.diag.message_primary or "Chat request unavailable.") from None
        except (psycopg.OperationalError, psycopg.errors.QueryCanceled) as exc:
            raise Denied("Chat is temporarily unavailable. Try again shortly.") from exc

    def call(self, command, subject, session, *fields):
        # Only internally selected function names enter this query.
        parameters = ",".join(["%s"] * (2 + len(fields)))
        with self.connection() as db:
            return db.execute(
                "SELECT webos_chat." + command + "(" + parameters + ")", (subject, session, *fields)
            ).fetchone()[0]

    def live_state(self, subject, session):
        state = self.call("state", subject, session)
        return state["revision"], tuple(state["peers"])

    def live_revision(self, subject, session):
        return self.live_state(subject, session)[0]

    def dispatch(self, principal, request):
        op = request.get("operation")
        if not isinstance(op, str) or op not in OPERATIONS or request.get("resource") != "chat":
            raise Denied("Chat operation unavailable.")
        if set(request) != {"resource", "operation", *OPERATIONS[op]}:
            raise Denied("Invalid Chat request.")
        if principal.kind != "registered" or principal.deadline <= time.time():
            raise Denied("Sign in to use Chat.")
        actor = (principal.sub, principal.sid)
        if op == "snapshot":
            return self.call("snapshot", *actor)
        if op == "display-name":
            name = request["name"]
            if (
                not isinstance(name, str)
                or len(name.strip()) > 64
                or any(not c.isprintable() for c in name.strip())
            ):
                raise Denied("Use up to 64 printable characters for a display name.")
            return self.call("display_name", *actor, name.strip())
        if op == "search":
            term = request["query"]
            if not isinstance(term, str) or not 1 <= len(term.strip()) <= 64 or "\0" in term:
                raise Denied("Search for a username or display name.")
            return self.call("search", *actor, term.strip())
        if op.startswith("friend-") or op == "direct":
            return self.call("contact_command", *actor, identifier(request["peer"], "user:"), op)
        conversation = identifier(request["conversation"])
        if op == "messages":
            return self.call(
                "history", *actor, conversation, cursor(request["after"]), cursor(request["before"])
            )
        if op == "read":
            return self.call("mark_read", *actor, conversation, cursor(request["message"]))
        body = request["body"]
        if not isinstance(body, str) or not 1 <= len(body.strip()) <= 4000 or "\0" in body:
            raise Denied("Use 1 to 4000 characters for a message.")
        return self.call("send_message", *actor, conversation, identifier(request["clientId"]), body.strip())
