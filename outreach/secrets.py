"""Encrypted secret store: credential ciphertext at rest in the database.

Member mailbox credentials (SMTP/IMAP passwords, later OAuth tokens) must never
be stored in the clear and must never be an env var per member. They are
encrypted here with Fernet (AES-128-CBC + HMAC-SHA256) under a single app
master key (config.CRED_KEY) and written to the `secrets` table; the owning
row (e.g. mailboxes.secret_ref) keeps only a reference, never the plaintext.

This is the hosted analogue of Sellbird's keychain-backed secret store: on a
serverless host there is no OS keychain, so the ciphertext lives in the same
(Supabase) database, readable only with the master key held in the server env.

`cryptography` is an optional dependency (like psycopg) — it is imported lazily
so the rest of the app runs without it; only the mailbox feature needs it. The
plaintext is never logged and never returned by any API.
"""
from __future__ import annotations

import base64
import hashlib
import secrets as _pysecrets

from . import config, models
from . import db as dbmod


class SecretStoreError(RuntimeError):
    """A credential could not be stored or read. Message is safe to show."""


def available() -> bool:
    """True when the encryption backend can be used (cryptography installed)."""
    try:
        import cryptography  # noqa: F401
        from cryptography.fernet import Fernet  # noqa: F401
    except Exception:
        return False
    return True


def _fernet():
    try:
        from cryptography.fernet import Fernet
    except Exception as e:  # pragma: no cover - exercised only without the dep
        raise SecretStoreError(
            "credential encryption needs the 'cryptography' package "
            "(pip install cryptography)") from e
    key = (config.CRED_KEY or "").encode("utf-8")
    if not key:
        raise SecretStoreError("no master key configured (OUTREACH_CRED_KEY)")
    # Derive a stable 32-byte urlsafe-base64 Fernet key from the master secret.
    digest = hashlib.sha256(key).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def new_ref(prefix: str = "mbx") -> str:
    """A fresh, unguessable reference for a stored secret."""
    return f"{prefix}:{_pysecrets.token_hex(16)}"


def put(conn, ref: str, plaintext: str) -> None:
    """Encrypt and store `plaintext` under `ref` (insert or overwrite)."""
    if not isinstance(ref, str) or not ref:
        raise SecretStoreError("secret ref required")
    token = _fernet().encrypt((plaintext or "").encode("utf-8")).decode("ascii")
    now = models._now_iso()
    conn.execute(
        "INSERT INTO secrets (ref, ciphertext, created_at, updated_at) "
        "VALUES (?,?,?,?) "
        "ON CONFLICT(ref) DO UPDATE SET ciphertext=excluded.ciphertext, "
        "updated_at=excluded.updated_at "
        # RETURNING ref so the Postgres shim does not append its default
        # `RETURNING id` (the secrets table's primary key is ref, not id).
        "RETURNING ref",
        (ref, token, now, now),
    )
    dbmod.safe_commit(conn)


def get(conn, ref: str) -> str | None:
    """Return the decrypted plaintext for `ref`, or None if absent."""
    row = conn.execute(
        "SELECT ciphertext FROM secrets WHERE ref=?", (ref,)).fetchone()
    if row is None:
        return None
    token = (row[0] if not isinstance(row, dict) else row["ciphertext"])
    try:
        return _fernet().decrypt(token.encode("ascii")).decode("utf-8")
    except SecretStoreError:
        raise
    except Exception as e:
        # Wrong/rotated key, or tampered ciphertext — never leak detail.
        raise SecretStoreError(
            "stored credential could not be decrypted — the master key may "
            "have changed; reconnect the mailbox") from e


def delete(conn, ref: str) -> None:
    conn.execute("DELETE FROM secrets WHERE ref=?", (ref,))
    dbmod.safe_commit(conn)
