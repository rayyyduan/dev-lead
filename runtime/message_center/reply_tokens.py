"""8-character Crockford Base32 one-time reply tokens with persistent 5-strike revocation.

Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import sqlite3
from dataclasses import dataclass

from core.errors import KernelError
from core.schema import tx
from core.utils import now_ms

CROCKFORD_BASE32_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_CROCKFORD_CHARSET = frozenset(CROCKFORD_BASE32_ALPHABET)
REPLY_TOKEN_LENGTH = 8
MAX_REPLY_TOKEN_FAILURES = 5
ERR_UNAUTHORIZED = "UNAUTHORIZED"

_ACTIVE_STATES_SQL = "('allocated', 'submitted', 'running', 'unknown')"


def normalize_reply_token(token: str) -> str:
    """Strip surrounding whitespace and uppercase a candidate reply token."""
    return str(token or "").strip().upper()


def is_valid_reply_token_format(token: str) -> bool:
    """Return True iff `token` (after strip+upper) is an 8-char Crockford Base32 code."""
    clean = normalize_reply_token(token)
    return len(clean) == REPLY_TOKEN_LENGTH and all(ch in _CROCKFORD_CHARSET for ch in clean)


def hash_reply_token(token: str) -> str:
    """Return SHA-256 hex digest of normalized reply token (empty string for empty input)."""
    clean = normalize_reply_token(token)
    if not clean:
        return ""
    return hashlib.sha256(clean.encode("utf-8")).hexdigest()


def generate_reply_token() -> tuple[str, str]:
    """Generate an 8-char uppercase Crockford Base32 token and its SHA-256 hex digest."""
    plaintext = "".join(secrets.choice(CROCKFORD_BASE32_ALPHABET) for _ in range(REPLY_TOKEN_LENGTH))
    return plaintext, hash_reply_token(plaintext)


@dataclass(frozen=True)
class TokenVerificationResult:
    ok: bool
    invocation_id: str = ""
    delivery_id: str = ""
    fail_count: int = 0
    revoked: bool = False
    reason: str = ""


def _resolve_target_active_invocation_row(
    conn: sqlite3.Connection,
    *,
    invocation_id: str = "",
    delivery_id: str = "",
    message_id: str = "",
    correlation_id: str = "",
) -> sqlite3.Row | None:
    inv_id = str(invocation_id or "").strip()
    if inv_id:
        return conn.execute(
            f"SELECT i.*, m.expires_at_ms AS msg_expires_at_ms "
            f"FROM mc_invocations i "
            f"JOIN mc_deliveries d ON d.delivery_id = i.delivery_id "
            f"JOIN mc_messages m ON m.message_id = d.message_id "
            f"WHERE i.invocation_id = ? AND i.state IN {_ACTIVE_STATES_SQL} LIMIT 1",
            (inv_id,),
        ).fetchone()

    dlv_id = str(delivery_id or "").strip()
    if dlv_id:
        return conn.execute(
            f"SELECT i.*, m.expires_at_ms AS msg_expires_at_ms "
            f"FROM mc_invocations i "
            f"JOIN mc_deliveries d ON d.delivery_id = i.delivery_id "
            f"JOIN mc_messages m ON m.message_id = d.message_id "
            f"WHERE i.delivery_id = ? AND i.state IN {_ACTIVE_STATES_SQL} "
            f"ORDER BY i.attempt DESC LIMIT 1",
            (dlv_id,),
        ).fetchone()

    msg_ref = str(message_id or "").strip()
    corr_ref = str(correlation_id or "").strip()
    if msg_ref or corr_ref:
        return conn.execute(
            f"SELECT i.*, m.expires_at_ms AS msg_expires_at_ms "
            f"FROM mc_invocations i "
            f"JOIN mc_deliveries d ON d.delivery_id = i.delivery_id "
            f"JOIN mc_messages m ON m.message_id = d.message_id "
            f"WHERE (m.message_id = ? OR m.correlation_id = ?) AND i.state IN {_ACTIVE_STATES_SQL} "
            f"ORDER BY i.started_at_ms DESC, i.attempt DESC LIMIT 1",
            (msg_ref or corr_ref, corr_ref or msg_ref),
        ).fetchone()
    return None


def _record_failed_attempt_in_tx(
    conn: sqlite3.Connection,
    invocation_id: str,
    *,
    max_failures: int = MAX_REPLY_TOKEN_FAILURES,
) -> tuple[int, bool]:
    """Atomically increment `token_fail_count`; clear `reply_token_hash` once count >= `max_failures`."""
    conn.execute(
        "UPDATE mc_invocations "
        "SET token_fail_count = token_fail_count + 1, "
        "    reply_token_hash = CASE WHEN token_fail_count + 1 >= ? THEN '' ELSE reply_token_hash END "
        "WHERE invocation_id = ?",
        (int(max_failures), invocation_id),
    )
    row = conn.execute(
        "SELECT token_fail_count, reply_token_hash FROM mc_invocations WHERE invocation_id = ?",
        (invocation_id,),
    ).fetchone()
    if row is None:
        return 0, False
    count = int(row["token_fail_count"] or 0)
    revoked = count >= int(max_failures) or not str(row["reply_token_hash"] or "")
    return count, revoked


def verify_reply_token_in_tx(
    conn: sqlite3.Connection,
    token: str,
    *,
    invocation_id: str = "",
    delivery_id: str = "",
    message_id: str = "",
    correlation_id: str = "",
    now_ms_val: int | None = None,
    ttl_ms: int | None = None,
    consume_hash: bool = False,
    max_failures: int = MAX_REPLY_TOKEN_FAILURES,
) -> TokenVerificationResult:
    """Verify an 8-char reply token inside an active transaction, incrementing `token_fail_count` on mismatch.

    Callers that need failure counters persisted MUST commit the transaction before raising `KernelError`.
    """
    ts = now_ms() if now_ms_val is None else int(now_ms_val)
    row = _resolve_target_active_invocation_row(
        conn,
        invocation_id=invocation_id,
        delivery_id=delivery_id,
        message_id=message_id,
        correlation_id=correlation_id,
    )
    if row is None:
        return TokenVerificationResult(ok=False, reason="NO_ACTIVE_INVOCATION")

    inv_id = str(row["invocation_id"])
    dlv_id = str(row["delivery_id"])
    stored_hash = str(row["reply_token_hash"] or "")
    fail_count = int(row["token_fail_count"] or 0) if "token_fail_count" in row.keys() else 0
    msg_exp = row["msg_expires_at_ms"]
    started_at = int(row["started_at_ms"] or 0)

    if msg_exp is not None and int(msg_exp) <= ts:
        return TokenVerificationResult(
            ok=False, invocation_id=inv_id, delivery_id=dlv_id, fail_count=fail_count, reason="EXPIRED",
        )
    if ttl_ms is not None and ttl_ms > 0 and (ts - started_at) >= int(ttl_ms):
        return TokenVerificationResult(
            ok=False, invocation_id=inv_id, delivery_id=dlv_id, fail_count=fail_count, reason="EXPIRED",
        )

    if fail_count >= int(max_failures) or not stored_hash:
        return TokenVerificationResult(
            ok=False, invocation_id=inv_id, delivery_id=dlv_id, fail_count=fail_count,
            revoked=True, reason="REVOKED" if fail_count >= int(max_failures) else "EMPTY_TOKEN",
        )

    clean = normalize_reply_token(token)
    cand_hash = hash_reply_token(clean) if is_valid_reply_token_format(clean) else ""
    if not cand_hash or not hmac.compare_digest(stored_hash, cand_hash):
        new_count, revoked = _record_failed_attempt_in_tx(conn, inv_id, max_failures=max_failures)
        return TokenVerificationResult(
            ok=False, invocation_id=inv_id, delivery_id=dlv_id, fail_count=new_count,
            revoked=revoked, reason="REVOKED" if revoked else "MISMATCH",
        )

    if consume_hash:
        cur = conn.execute(
            f"UPDATE mc_invocations SET reply_token_hash = '' "
            f"WHERE invocation_id = ? AND state IN {_ACTIVE_STATES_SQL} "
            f"  AND reply_token_hash = ? AND token_fail_count < ?",
            (inv_id, stored_hash, int(max_failures)),
        )
        if cur.rowcount != 1:
            return TokenVerificationResult(
                ok=False, invocation_id=inv_id, delivery_id=dlv_id, fail_count=fail_count, reason="ALREADY_CONSUMED",
            )

    return TokenVerificationResult(
        ok=True, invocation_id=inv_id, delivery_id=dlv_id, fail_count=fail_count, revoked=False, reason="OK",
    )


def verify_and_consume_reply_token(
    conn: sqlite3.Connection,
    token: str,
    *,
    invocation_id: str = "",
    delivery_id: str = "",
    message_id: str = "",
    correlation_id: str = "",
    now_ms_val: int | None = None,
    ttl_ms: int | None = None,
    max_failures: int = MAX_REPLY_TOKEN_FAILURES,
) -> TokenVerificationResult:
    """Atomically verify and single-use consume a reply token; persists fail count & 5-strike revocation."""
    with tx(conn):
        res = verify_reply_token_in_tx(
            conn,
            token,
            invocation_id=invocation_id,
            delivery_id=delivery_id,
            message_id=message_id,
            correlation_id=correlation_id,
            now_ms_val=now_ms_val,
            ttl_ms=ttl_ms,
            consume_hash=True,
            max_failures=max_failures,
        )
    if not res.ok:
        raise KernelError(
            ERR_UNAUTHORIZED,
            "Reply token revoked after too many failed attempts (Fail-Closed)."
            if res.revoked
            else "Invalid or expired reply_token (Fail-Closed).",
            details={
                "reason": res.reason,
                "failCount": res.fail_count,
                "revoked": res.revoked,
            },
        )
    return res


def find_active_invocation_by_reply_token(
    conn: sqlite3.Connection,
    token: str,
    *,
    now_ms_val: int | None = None,
    max_failures: int = MAX_REPLY_TOKEN_FAILURES,
) -> list[tuple[str, str]]:
    """Return `(invocation_id, correlation_id)` pairs matching an active, non-expired, non-revoked token."""
    clean = normalize_reply_token(token)
    if not is_valid_reply_token_format(clean):
        return []
    cand_hash = hash_reply_token(clean)
    ts = now_ms() if now_ms_val is None else int(now_ms_val)
    rows = conn.execute(
        f"SELECT i.invocation_id, i.reply_token_hash, i.token_fail_count, m.correlation_id, m.expires_at_ms "
        f"FROM mc_invocations i "
        f"JOIN mc_deliveries d ON d.delivery_id = i.delivery_id "
        f"JOIN mc_messages m ON m.message_id = d.message_id "
        f"WHERE i.state IN {_ACTIVE_STATES_SQL} AND i.reply_token_hash != '' AND i.token_fail_count < ?",
        (int(max_failures),),
    ).fetchall()
    matched: list[tuple[str, str]] = []
    for row in rows:
        exp = row["expires_at_ms"]
        if exp is not None and int(exp) <= ts:
            continue
        if hmac.compare_digest(str(row["reply_token_hash"] or ""), cand_hash):
            matched.append((str(row["invocation_id"]), str(row["correlation_id"])))
    return matched


__all__ = [
    "CROCKFORD_BASE32_ALPHABET",
    "MAX_REPLY_TOKEN_FAILURES",
    "REPLY_TOKEN_LENGTH",
    "TokenVerificationResult",
    "find_active_invocation_by_reply_token",
    "generate_reply_token",
    "hash_reply_token",
    "is_valid_reply_token_format",
    "normalize_reply_token",
    "verify_and_consume_reply_token",
    "verify_reply_token_in_tx",
]
