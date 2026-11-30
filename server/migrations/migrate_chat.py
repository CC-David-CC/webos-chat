"""Rehearse or commit the registered Chat store from its stopped gateway."""

import argparse
import fcntl
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

import psycopg
from cryptography.hazmat.primitives import serialization
from import_chat import transfer
from webos_accounts import jose


def migrate(root, issuer_dir, service, action):
    marker = json.loads((root / "development.json").read_text())
    if (marker.get("schema"), marker.get("status")) != ("webos-development-state/2", "ready"):
        raise ValueError("An initialized WebOS gateway is required")
    key = serialization.load_pem_private_key((issuer_dir / "issuer.pem").read_bytes(), password=None)
    thumbprint = jose.thumbprint(jose.public_jwk(key))
    if marker.get("accountRegistry") == "postgresql" and marker.get("issuerThumbprint") != thumbprint:
        raise ValueError("The gateway issuer binding differs")
    source = (root / "chat-state/chat.sqlite3").resolve(strict=True)
    with closing(sqlite3.connect(source.as_uri() + "?mode=rw", uri=True, timeout=5)) as local:
        local.execute("BEGIN IMMEDIATE")
        with psycopg.connect(service=service, connect_timeout=5) as db:
            db.execute("SET LOCAL lock_timeout='5s'")
            result = transfer(local, db, origin=marker["origin"], thumbprint=thumbprint)
            if action == "rehearse":
                db.rollback()
    return {**result, "action": action}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("rehearse", "commit"))
    parser.add_argument("--state-root", type=Path, required=True)
    parser.add_argument("--issuer-dir", type=Path)
    parser.add_argument("--migration-service", required=True)
    args = parser.parse_args()
    with os.fdopen(os.open(args.state_root / ".development.lock", os.O_RDWR | os.O_NOFOLLOW), "r+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        print(
            json.dumps(
                migrate(
                    args.state_root,
                    args.issuer_dir or args.state_root / "identity",
                    args.migration_service,
                    args.action,
                ),
                indent=2,
            )
        )


if __name__ == "__main__":
    try:
        main()
    except BlockingIOError:
        raise SystemExit("The gateway still owns this state root") from None
    except psycopg.Error as exc:
        raise SystemExit("Chat migration failed with SQLSTATE " + str(exc.sqlstate)) from None
