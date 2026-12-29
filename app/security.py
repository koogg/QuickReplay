from __future__ import annotations

import base64
import hashlib
import hmac
import os

_ALGORITHM = "pbkdf2_sha256"
_ITERATIONS = 260_000
MIN_PASSWORD_LENGTH = 4
MIN_ACCOUNT_PASSWORD_LENGTH = 8


def account_password_error(password: str, confirmation: str, other_hashes: list[str]) -> str:
    if len(password) < MIN_ACCOUNT_PASSWORD_LENGTH:
        return f"账号密码至少需要 {MIN_ACCOUNT_PASSWORD_LENGTH} 个字符。"
    if password != confirmation:
        return "两次输入的密码不一致。"
    if any(verify_password(password, stored) for stored in other_hashes):
        return "账号密码须与管理密码不同。"
    return ""


def hash_password(password: str, *, iterations: int = _ITERATIONS) -> str:
    """Return a salted PBKDF2 hash for persistent storage."""
    if not password:
        return ""
    salt = os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return "{}${}${}${}".format(
        _ALGORITHM,
        iterations,
        base64.b64encode(salt).decode("ascii"),
        base64.b64encode(digest).decode("ascii"),
    )


def parse_hash(stored: str) -> tuple[int, bytes, bytes] | None:
    if not isinstance(stored, str) or len(stored) > 256:
        return None
    try:
        algorithm, iterations_text, salt_text, digest_text = stored.split("$")
        if algorithm != _ALGORITHM:
            return None
        iterations = int(iterations_text)
        salt = base64.b64decode(salt_text, validate=True)
        expected = base64.b64decode(digest_text, validate=True)
    except (TypeError, ValueError):
        return None
    if not 1 <= iterations <= 2_000_000 or len(salt) != 16 or len(expected) != 32:
        return None
    return iterations, salt, expected


def verify_password(password: str, stored: str) -> bool:
    parsed = parse_hash(stored)
    if not password or parsed is None:
        return False
    iterations, salt, expected = parsed
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return hmac.compare_digest(digest, expected)
