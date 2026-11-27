"""Independent password & bearer-session authentication for Cloud API."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from .config import CloudAppError
from .db.models import CloudSession, CloudUser

_SCRYPT_N = 16384
_SCRYPT_R = 8
_SCRYPT_P = 1


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=32,
    )
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        scheme, n_s, r_s, p_s, salt_hex, digest_hex = stored_hash.split("$")
        if scheme != "scrypt":
            return False
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(digest_hex)
        derived = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=int(n_s),
            r=int(r_s),
            p=int(p_s),
            dklen=len(expected),
        )
        return hmac.compare_digest(derived, expected)
    except Exception:
        return False


def hash_session_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class Principal:
    user_id: str
    username: str
    display_name: str
    session_id: str
    expires_at: datetime


class AuthService:
    """PostgreSQL-backed account registration and bearer session manager."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        *,
        session_ttl_seconds: int = 86400,
        allow_registration: bool = True,
    ) -> None:
        self._session_factory = session_factory
        self._session_ttl_seconds = max(60, int(session_ttl_seconds))
        self._allow_registration = allow_registration

    def register_user(self, *, username: str, password: str, display_name: str | None = None) -> CloudUser:
        if not self._allow_registration:
            raise CloudAppError(403, "REGISTRATION_DISABLED", "Account registration is disabled.")
        clean_username = username.strip().lower()
        if len(clean_username) < 2 or len(clean_username) > 64:
            raise CloudAppError(
                422,
                "INVALID_USERNAME",
                "Username must be between 2 and 64 characters.",
                field_path="username",
            )
        if len(password) < 8:
            raise CloudAppError(
                422,
                "WEAK_PASSWORD",
                "Password must be at least 8 characters long.",
                field_path="password",
            )
        clean_display = (display_name or clean_username).strip() or clean_username
        now = _utc_now()
        user = CloudUser(
            id=str(uuid.uuid4()),
            username=clean_username,
            display_name=clean_display[:120],
            password_hash=hash_password(password),
            is_active=True,
            created_at=now,
        )
        with self._session_factory() as session:
            session.add(user)
            try:
                session.commit()
            except IntegrityError as exc:
                session.rollback()
                raise CloudAppError(
                    409,
                    "USERNAME_TAKEN",
                    f"Username '{clean_username}' is already registered.",
                    field_path="username",
                ) from exc
            session.refresh(user)
            return user

    def login(self, *, username: str, password: str) -> tuple[Principal, str]:
        clean_username = username.strip().lower()
        with self._session_factory() as session:
            user = session.execute(
                select(CloudUser).where(CloudUser.username == clean_username)
            ).scalar_one_or_none()
            if user is None or not user.is_active or not verify_password(password, user.password_hash):
                raise CloudAppError(401, "INVALID_CREDENTIALS", "Invalid username or password.")

            now = _utc_now()
            expires_at = now + timedelta(seconds=self._session_ttl_seconds)
            raw_token = secrets.token_urlsafe(32)
            sess_row = CloudSession(
                id=str(uuid.uuid4()),
                user_id=user.id,
                token_hash=hash_session_token(raw_token),
                expires_at=expires_at,
                revoked_at=None,
                created_at=now,
            )
            session.add(sess_row)
            session.commit()
            return (
                Principal(
                    user_id=user.id,
                    username=user.username,
                    display_name=user.display_name,
                    session_id=sess_row.id,
                    expires_at=expires_at,
                ),
                raw_token,
            )

    def logout(self, session_id: str) -> None:
        now = _utc_now()
        with self._session_factory() as session:
            sess_row = session.get(CloudSession, session_id)
            if sess_row is not None and sess_row.revoked_at is None:
                sess_row.revoked_at = now
                session.commit()

    def authenticate(self, authorization_header: str | None) -> Principal:
        if not authorization_header or not authorization_header.startswith("Bearer "):
            raise CloudAppError(401, "UNAUTHORIZED", "Missing or malformed Bearer authorization token.")
        raw_token = authorization_header.removeprefix("Bearer ").strip()
        if not raw_token:
            raise CloudAppError(401, "UNAUTHORIZED", "Empty Bearer authorization token.")
        token_digest = hash_session_token(raw_token)
        now = _utc_now()

        with self._session_factory() as session:
            row = session.execute(
                select(CloudSession, CloudUser)
                .join(CloudUser, CloudSession.user_id == CloudUser.id)
                .where(CloudSession.token_hash == token_digest)
            ).first()
            if row is None:
                raise CloudAppError(401, "INVALID_SESSION", "Cloud session token is invalid.")
            sess_row, user = row
            if sess_row.revoked_at is not None:
                raise CloudAppError(401, "SESSION_REVOKED", "Cloud session token has been revoked.")
            if _ensure_utc(sess_row.expires_at) <= now:
                raise CloudAppError(401, "SESSION_EXPIRED", "Cloud session token has expired.")
            if not user.is_active:
                raise CloudAppError(403, "USER_DISABLED", "Cloud user account is disabled.")
            return Principal(
                user_id=user.id,
                username=user.username,
                display_name=user.display_name,
                session_id=sess_row.id,
                expires_at=_ensure_utc(sess_row.expires_at),
            )
