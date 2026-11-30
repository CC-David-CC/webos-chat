"""Bind the stopped gateway to the accepted Chat snapshot and retire its old writer."""

import argparse
import fcntl
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import NamedTemporaryFile

import psycopg
from cryptography.hazmat.primitives import serialization
from import_chat import fingerprint, validate_schema
from webos_accounts import jose


def sync_directory(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def activate(root, issuer, service):
    marker = root / "development.json"
    metadata = json.loads(marker.read_text())
    if (metadata.get("schema"), metadata.get("status"), metadata.get("accountRegistry")) != (
        "webos-development-state/2",
        "ready",
        "postgresql",
    ):
        raise ValueError("Activate the gateway account registry before Chat")
    key = serialization.load_pem_private_key((issuer / "issuer.pem").read_bytes(), password=None)
    thumbprint = jose.thumbprint(jose.public_jwk(key))
    if thumbprint != metadata.get("issuerThumbprint"):
        raise ValueError("Gateway issuer key differs")
    old, archive = root / "chat-state", root / "chat-before-postgres"
    if old.is_symlink() or archive.is_symlink() or old.is_dir() == archive.is_dir():
        raise ValueError("Expected one private Chat source directory")
    path = (old if old.is_dir() else archive) / "chat.sqlite3"
    if path.is_symlink():
        raise ValueError("Expected a direct Chat database file")
    with closing(
        sqlite3.connect(path.resolve(strict=True).as_uri() + "?mode=rw", uri=True, timeout=5)
    ) as source:
        source.execute("BEGIN IMMEDIATE")
        validate_schema(source)
        digest, _, _ = fingerprint(source)
        with psycopg.connect(service=service, connect_timeout=5) as db:
            if db.execute("SELECT * FROM webos_chat.authority()").fetchall() != [
                (metadata["origin"], thumbprint, digest)
            ]:
                raise ValueError("This Chat database has not accepted the retained source")
        if metadata.get("registeredChatDigest", digest.hex()) != digest.hex():
            raise ValueError("Gateway was previously bound to a different Chat checkpoint")
        if old.is_dir():
            old.rename(archive)
            sync_directory(root)
        metadata.update(registeredChat="postgresql", registeredChatDigest=digest.hex())
        with NamedTemporaryFile(mode="w", dir=root, delete=False) as tmp:
            json.dump(metadata, tmp)
            tmp.write("\n")
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp.name, marker)
        sync_directory(root)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-root", type=Path, required=True)
    parser.add_argument("--issuer-dir", type=Path, required=True)
    parser.add_argument("--chat-service", required=True)
    args = parser.parse_args()
    try:
        with os.fdopen(
            os.open(args.state_root / ".development.lock", os.O_RDWR | os.O_NOFOLLOW), "r+b"
        ) as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            activate(args.state_root, args.issuer_dir, args.chat_service)
    except BlockingIOError:
        raise SystemExit("The gateway still owns this state root") from None
    print("Gateway activated for PostgreSQL Chat.")
