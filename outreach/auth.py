"""Membership authentication — accounts, passwords, sessions.

Design (stdlib only, loopback-first):

* Passwords: scrypt (hashlib) with per-user random salt; parameters are
  encoded in the stored string so they can be raised later without
  invalidating old hashes. Plaintext is never stored or logged.
* Sessions: the bearer token is 32 random bytes handed to the browser in
  an HttpOnly, SameSite=Strict cookie. The database stores only its
  SHA-256, so a leaked database cannot be replayed as logins.
* Login throttle: 5 consecutive failures lock the account for 15 minutes
  (tracked per-user in the DB; loopback-only means this is a guard against
  scripted mistakes, not a hostile internet).
* Timing: password verification uses constant-time comparison; unknown
  accounts return the same generic error as wrong passwords (no user
  enumeration).

This is single-machine membership for the local tool — not a hardened
multi-tenant identity system. See docs/ROADMAP.md before exposing it to a
network.
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
import sqlite3
from datetime import datetime, timedelta

from . import db as dbmod
from . import verify

SESSION_DAYS = 7
MAX_FAILED_ATTEMPTS = 5
LOCK_MINUTES = 15
MIN_PASSWORD_LEN = 10

_SCRYPT_N, _SCRYPT_R, _SCRYPT_P = 2 ** 14, 8, 1


class AuthError(ValueError):
    """Membership error with an HTTP-safe message (never leaks which part
    of the credential pair was wrong)."""


# ---- passwords -----------------------------------------------------------

def hash_password(password: str) -> str:
    if not isinstance(password, str) or len(password) < MIN_PASSWORD_LEN:
        raise AuthError(f"password must be at least {MIN_PASSWORD_LEN} characters")
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt,
                            n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P, dklen=32)
    return (f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}$"
            f"{salt.hex()}${digest.hex()}")


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt_hex, digest_hex = stored.split("$")
        if scheme != "scrypt":
            return False
        digest = hashlib.scrypt(password.encode("utf-8"),
                                salt=bytes.fromhex(salt_hex),
                                n=int(n), r=int(r), p=int(p), dklen=32)
        return hmac.compare_digest(digest.hex(), digest_hex)
    except (ValueError, TypeError):
        return False


# ---- users ---------------------------------------------------------------

def get_user_by_email(conn: sqlite3.Connection, email: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM users WHERE email=?",
                        (verify.normalize(email),)).fetchone()


def has_users(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] > 0


def count_users(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT COUNT(*) FROM users").fetchone()[0])


def list_users(conn: sqlite3.Connection) -> list[dict]:
    """Members for the management UI. Never returns password hashes; adds a
    computed `locked` flag (a lock in the future, per the login throttle)."""
    now = _now().replace(microsecond=0).isoformat()
    rows = conn.execute(
        "SELECT id, email, display_name, created_at, failed_attempts, "
        "locked_until FROM users ORDER BY created_at, id").fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["locked"] = bool(d["locked_until"]) and d["locked_until"] > now
        out.append(d)
    return out


_UNSET = object()   # sentinel: "argument not supplied" (distinct from None)


def get_user(conn: sqlite3.Connection, user_id: int) -> dict | None:
    """One member for the view/edit UI. Never returns the password hash; adds
    the computed `locked` flag and owned-data counts (workspace scoping keys on
    owner_email, so these are what this member can see)."""
    r = conn.execute(
        "SELECT id, email, display_name, created_at, failed_attempts, "
        "locked_until FROM users WHERE id=?", (int(user_id),)).fetchone()
    if r is None:
        return None
    now = _now().replace(microsecond=0).isoformat()
    d = dict(r)
    d["locked"] = bool(d["locked_until"]) and d["locked_until"] > now
    for tbl in ("companies", "contacts", "campaigns"):
        d[f"{tbl}_count"] = int(conn.execute(
            f"SELECT COUNT(*) FROM {tbl} WHERE owner_email=?",
            (d["email"],)).fetchone()[0])
    return d


def update_user(conn: sqlite3.Connection, user_id: int,
                display_name: object = _UNSET,
                password: str | None = None) -> None:
    """Edit a member: set display_name (pass "" to clear) and/or reset the
    password. Omitted fields are left unchanged. Raises if not found."""
    user_id = int(user_id)
    if conn.execute("SELECT 1 FROM users WHERE id=?", (user_id,)).fetchone() is None:
        raise AuthError("member not found")
    sets: list[str] = []
    args: list = []
    if display_name is not _UNSET:
        sets.append("display_name=?")
        args.append((str(display_name or "")).strip() or None)
    if password:
        sets.append("password_hash=?")
        args.append(hash_password(password))   # validates length
    if not sets:
        return
    args.append(user_id)
    conn.execute(f"UPDATE users SET {', '.join(sets)} WHERE id=?", args)
    dbmod.safe_commit(conn)


def delete_user(conn: sqlite3.Connection, user_id: int,
                acting_user_id: int | None = None) -> None:
    """Remove a member. Guards against two self-lockout mistakes: you cannot
    delete your own account, and the last remaining member cannot be
    removed. The member's sessions cascade away (FK ON DELETE CASCADE)."""
    user_id = int(user_id)
    if acting_user_id is not None and user_id == int(acting_user_id):
        raise AuthError("you cannot remove your own account")
    if conn.execute("SELECT 1 FROM users WHERE id=?", (user_id,)).fetchone() is None:
        raise AuthError("member not found")
    if count_users(conn) <= 1:
        raise AuthError("cannot remove the last remaining member")
    conn.execute("DELETE FROM users WHERE id=?", (user_id,))
    dbmod.safe_commit(conn)


def unlock_user(conn: sqlite3.Connection, user_id: int) -> None:
    """Clear a login lockout: reset the failure counter and lock window."""
    cur = conn.execute(
        "UPDATE users SET failed_attempts=0, locked_until=NULL WHERE id=?",
        (int(user_id),))
    if cur.rowcount == 0:
        raise AuthError("member not found")
    dbmod.safe_commit(conn)


def register(conn: sqlite3.Connection, email: str, password: str,
             display_name: str = "") -> int:
    """Create a member. Open ONLY for the very first account; afterwards a
    valid session is required (enforced by the caller in the server layer,
    which knows the session state)."""
    if verify.classify(email).status != "valid":
        raise AuthError("a valid email address is required")
    if "@" not in email:
        raise AuthError("a valid email address is required")
    password_hash = hash_password(password)  # validates length
    try:
        cur = conn.execute(
            "INSERT INTO users (email, display_name, password_hash) VALUES (?,?,?)",
            (verify.normalize(email), (display_name or "").strip() or None,
             password_hash))
    except sqlite3.IntegrityError:
        raise AuthError("an account with that email already exists")
    dbmod.safe_commit(conn)
    return int(cur.lastrowid)


# ---- workspaces ----------------------------------------------------------
# A workspace is identified by its OWNER's email — the same owner_email already
# stamped on every data row — so acting "in a workspace" just means scoping
# reads/writes to that owner_email (models.set_actor). Each user owns their own
# workspace implicitly; workspace_members grants access to others' workspaces.

def is_workspace_member(conn, workspace_owner: str, email: str) -> bool:
    """True if `email` may act in the workspace owned by `workspace_owner`
    (always true for the owner themselves)."""
    workspace_owner = verify.normalize(workspace_owner or "")
    email = verify.normalize(email or "")
    if not workspace_owner or not email:
        return False
    if workspace_owner == email:
        return True
    row = conn.execute(
        "SELECT 1 FROM workspace_members WHERE workspace_owner=? AND member_email=?",
        (workspace_owner, email)).fetchone()
    return row is not None


def active_workspace_for(conn, user) -> str:
    """The workspace (owner_email) this signed-in user should act in: their
    saved selection if they still have access, else their own workspace. Falls
    back safely so a revoked membership can never keep leaking another's data."""
    email = verify.normalize(user["email"])
    try:
        chosen = user["active_workspace"]
    except (KeyError, IndexError, TypeError):
        chosen = None
    chosen = verify.normalize(chosen) if chosen else ""
    if chosen and chosen != email and is_workspace_member(conn, chosen, email):
        return chosen
    return email


def _workspace_name(conn, owner_email: str) -> str:
    r = conn.execute("SELECT display_name, email FROM users WHERE email=?",
                     (owner_email,)).fetchone()
    if r is None:
        return owner_email
    d = dict(r)
    return (d.get("display_name") or d.get("email") or owner_email)


def list_workspaces(conn, email: str) -> list[dict]:
    """Workspaces this user can act in: their own first, then any they were
    added to. Each: {owner, name, role, owned}."""
    email = verify.normalize(email or "")
    out = [{"owner": email, "name": _workspace_name(conn, email),
            "role": "owner", "owned": True}]
    rows = conn.execute(
        "SELECT workspace_owner, role FROM workspace_members "
        "WHERE member_email=? ORDER BY created_at, workspace_owner",
        (email,)).fetchall()
    for r in rows:
        d = dict(r)
        owner = d["workspace_owner"]
        if owner == email:
            continue
        out.append({"owner": owner, "name": _workspace_name(conn, owner),
                    "role": d.get("role") or "member", "owned": False})
    return out


def set_active_workspace(conn, user_id: int, email: str, workspace_owner: str) -> str:
    """Switch the user's active workspace. Rejects a workspace they can't
    access. Returns the workspace actually set (normalized)."""
    workspace_owner = verify.normalize(workspace_owner or "")
    email = verify.normalize(email or "")
    if not workspace_owner:
        raise AuthError("a workspace is required")
    if not is_workspace_member(conn, workspace_owner, email):
        raise AuthError("you don't have access to that workspace")
    # Store NULL for the member's own workspace so a future rename/email change
    # never strands them on a stale value.
    stored = None if workspace_owner == email else workspace_owner
    conn.execute("UPDATE users SET active_workspace=? WHERE id=?",
                 (stored, int(user_id)))
    dbmod.safe_commit(conn)
    return workspace_owner


def list_workspace_members(conn, workspace_owner: str) -> list[dict]:
    """Everyone who can act in a workspace: the owner (role 'owner') plus added
    members. Each: {email, name, role, owner (bool)}."""
    workspace_owner = verify.normalize(workspace_owner or "")
    out = [{"email": workspace_owner, "name": _workspace_name(conn, workspace_owner),
            "role": "owner", "owner": True}]
    rows = conn.execute(
        "SELECT member_email, role FROM workspace_members "
        "WHERE workspace_owner=? ORDER BY created_at, member_email",
        (workspace_owner,)).fetchall()
    for r in rows:
        d = dict(r)
        if d["member_email"] == workspace_owner:
            continue
        out.append({"email": d["member_email"],
                    "name": _workspace_name(conn, d["member_email"]),
                    "role": d.get("role") or "member", "owner": False})
    return out


def add_workspace_member(conn, workspace_owner: str, member_email: str,
                         role: str = "member") -> None:
    """Add a registered user to a workspace. The user must already have an
    account (we add existing users, we don't create them here)."""
    workspace_owner = verify.normalize(workspace_owner or "")
    member_email = verify.normalize(member_email or "")
    if "@" not in member_email:
        raise AuthError("a valid email address is required")
    if member_email == workspace_owner:
        raise AuthError("you already own this workspace")
    if get_user_by_email(conn, member_email) is None:
        raise AuthError("that person doesn't have an account yet — they need to "
                        "sign up first, then you can add them")
    role = (role or "member").strip().lower()
    if role not in ("member", "admin"):
        role = "member"
    try:
        conn.execute(
            "INSERT INTO workspace_members (workspace_owner, member_email, role) "
            "VALUES (?,?,?)", (workspace_owner, member_email, role))
    except sqlite3.IntegrityError:
        raise AuthError("that person is already in this workspace")
    dbmod.safe_commit(conn)


def remove_workspace_member(conn, workspace_owner: str, member_email: str) -> None:
    """Remove a member from a workspace. The owner can't be removed; any member
    whose active workspace was this one is reset to their own on next request."""
    workspace_owner = verify.normalize(workspace_owner or "")
    member_email = verify.normalize(member_email or "")
    conn.execute(
        "DELETE FROM workspace_members WHERE workspace_owner=? AND member_email=?",
        (workspace_owner, member_email))
    dbmod.safe_commit(conn)


# ---- sessions ------------------------------------------------------------

def _now() -> datetime:
    return datetime.now()


def create_session(conn: sqlite3.Connection, user_id: int) -> str:
    """Create a session and return the bearer token (caller sets the
    cookie). Only the token's SHA-256 is stored."""
    token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    expires = (_now() + timedelta(days=SESSION_DAYS)).replace(
        microsecond=0).isoformat()
    # Opportunistic cleanup of expired rows.
    conn.execute("DELETE FROM sessions WHERE expires_at < ?",
                 (_now().replace(microsecond=0).isoformat(),))
    conn.execute("INSERT INTO sessions (token_hash, user_id, expires_at) "
                 "VALUES (?,?,?)", (token_hash, user_id, expires))
    dbmod.safe_commit(conn)
    return token


def validate_session(conn: sqlite3.Connection, token: str | None) -> sqlite3.Row | None:
    """Return the user row for a valid, unexpired session token, else None."""
    if not token:
        return None
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    row = conn.execute(
        "SELECT u.id, u.email, u.display_name, u.active_workspace FROM sessions s "
        "JOIN users u ON u.id = s.user_id "
        "WHERE s.token_hash=? AND s.expires_at >= ?",
        (token_hash, _now().replace(microsecond=0).isoformat()),
    ).fetchone()
    return row


def delete_session(conn: sqlite3.Connection, token: str | None) -> None:
    if not token:
        return
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    conn.execute("DELETE FROM sessions WHERE token_hash=?", (token_hash,))
    dbmod.safe_commit(conn)


# ---- login ---------------------------------------------------------------

def login(conn: sqlite3.Connection, email: str, password: str) -> str:
    """Verify credentials and return a session token.

    Raises AuthError with a generic message for unknown accounts, wrong
    passwords, and locked accounts (the lock message does say locked — the
    actor can see their own lockout state).
    """
    user = get_user_by_email(conn, email or "")
    now = _now().replace(microsecond=0)
    if user is None:
        # Burn comparable time so unknown accounts aren't distinguishable.
        verify_password(password or "", f"scrypt${_SCRYPT_N}${_SCRYPT_R}"
                                        f"${_SCRYPT_P}{'$00'*2}")
        raise AuthError("invalid email or password")
    if user["locked_until"] and user["locked_until"] > now.isoformat():
        raise AuthError("account is temporarily locked — try again later")
    if not verify_password(password or "", user["password_hash"]):
        attempts = int(user["failed_attempts"]) + 1
        locked_until = None
        if attempts >= MAX_FAILED_ATTEMPTS:
            locked_until = (now + timedelta(minutes=LOCK_MINUTES)).isoformat()
            attempts = 0  # count restarts after the lock window
        conn.execute("UPDATE users SET failed_attempts=?, locked_until=? WHERE id=?",
                     (attempts, locked_until, user["id"]))
        dbmod.safe_commit(conn)
        if locked_until:
            raise AuthError("account is temporarily locked — try again later")
        raise AuthError("invalid email or password")
    conn.execute("UPDATE users SET failed_attempts=0, locked_until=NULL WHERE id=?",
                 (user["id"],))
    dbmod.safe_commit(conn)
    return create_session(conn, user["id"])
