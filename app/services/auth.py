from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hmac
import logging
import threading
from time import perf_counter
from uuid import UUID

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from sqlalchemy.orm import Session

from app.core.security import generate_token, hash_token
from app.models import Sesion, Usuario
from app.repository import editorial as editorial_repository
from app.services.errors import AuthenticationError, CsrfError, RateLimitError


INACTIVITY_LIMIT = timedelta(minutes=30)
ABSOLUTE_SESSION_LIMIT = timedelta(hours=12)
LOGIN_WINDOW = timedelta(minutes=15)
MAX_FAILURES_PER_EMAIL_IP = 5
MAX_FAILURES_PER_IP = 30
_password_hasher = PasswordHasher()
_dummy_password_hash = _password_hasher.hash("cms-blogdev-invalid-password")
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class LoginResult:
    usuario: Usuario
    sesion: Sesion
    session_token: str
    csrf_token: str


@dataclass(frozen=True)
class AuthenticatedSession:
    usuario: Usuario
    sesion: Sesion
    session_token: str


class LoginRateLimiter:
    """In-memory login limiter intended only for one local process instance."""

    def __init__(self) -> None:
        self._failures: dict[str, deque[datetime]] = defaultdict(deque)
        self._lock = threading.Lock()

    def _prune(self, key: str, now: datetime) -> deque[datetime]:
        entries = self._failures[key]
        while entries and now - entries[0] >= LOGIN_WINDOW:
            entries.popleft()
        return entries

    def check(self, ip_address: str, email: str, now: datetime) -> None:
        with self._lock:
            by_email = self._prune(f"email:{ip_address}:{email}", now)
            by_ip = self._prune(f"ip:{ip_address}", now)
            if len(by_email) >= MAX_FAILURES_PER_EMAIL_IP or len(by_ip) >= MAX_FAILURES_PER_IP:
                raise RateLimitError("LIMITE_LOGIN_EXCEDIDO")

    def record_failure(self, ip_address: str, email: str, now: datetime) -> None:
        with self._lock:
            self._prune(f"email:{ip_address}:{email}", now).append(now)
            self._prune(f"ip:{ip_address}", now).append(now)

    def clear_email(self, ip_address: str, email: str) -> None:
        with self._lock:
            self._failures.pop(f"email:{ip_address}:{email}", None)

    def reset(self) -> None:
        with self._lock:
            self._failures.clear()


login_rate_limiter = LoginRateLimiter()


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _verify_password(password: str, password_hash: str) -> bool:
    try:
        return _password_hasher.verify(password_hash, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def login(session: Session, *, email: str, password: str, ip_address: str) -> LoginResult:
    now = utc_now()
    login_rate_limiter.check(ip_address, email, now)
    started_at = perf_counter()
    try:
        user = editorial_repository.get_user_by_email(session, email)
    except Exception as error:
        logger.info(
            "event=auth_login_user_query duration_ms=%.1f outcome=error error_type=%s",
            (perf_counter() - started_at) * 1000,
            type(error).__name__,
        )
        raise
    logger.info("event=auth_login_user_query duration_ms=%.1f outcome=ok", (perf_counter() - started_at) * 1000)

    started_at = perf_counter()
    password_valid = _verify_password(password, user.password_hash if user else _dummy_password_hash)
    logger.info("event=auth_login_password_verification duration_ms=%.1f outcome=ok", (perf_counter() - started_at) * 1000)
    if user is None or not user.activo or not password_valid:
        login_rate_limiter.record_failure(ip_address, email, now)
        raise AuthenticationError("CREDENCIALES_INVALIDAS")

    login_rate_limiter.clear_email(ip_address, email)
    session_token = generate_token()
    csrf_token = generate_token()
    effective_expiration = min(now + INACTIVITY_LIMIT, now + ABSOLUTE_SESSION_LIMIT)
    db_session = Sesion(
        usuario_id=user.usuario_id,
        token_hash=hash_token(session_token),
        csrf_hash=hash_token(csrf_token),
        creada_en=now,
        ultima_actividad_en=now,
        vence_en=effective_expiration,
    )
    started_at = perf_counter()
    try:
        editorial_repository.save_session(session, db_session)
    except Exception as error:
        logger.info(
            "event=auth_login_session_flush duration_ms=%.1f outcome=error error_type=%s",
            (perf_counter() - started_at) * 1000,
            type(error).__name__,
        )
        raise
    logger.info("event=auth_login_session_flush duration_ms=%.1f outcome=ok", (perf_counter() - started_at) * 1000)
    return LoginResult(user, db_session, session_token, csrf_token)


def validate_session(session: Session, *, session_token: str, touch: bool = True) -> AuthenticatedSession:
    now = utc_now()
    db_session = editorial_repository.lock_session_by_token(session, hash_token(session_token))
    if db_session is None or db_session.revocada_en is not None or not db_session.usuario.activo:
        raise AuthenticationError("SESION_INVALIDA")

    absolute_expiration = db_session.creada_en + ABSOLUTE_SESSION_LIMIT
    if now >= db_session.vence_en or now >= absolute_expiration:
        raise AuthenticationError("SESION_INVALIDA")

    if touch:
        db_session.ultima_actividad_en = now
        db_session.vence_en = min(now + INACTIVITY_LIMIT, absolute_expiration)
        session.flush()
    return AuthenticatedSession(db_session.usuario, db_session, session_token)


def validate_csrf(authenticated: AuthenticatedSession, csrf_token: str | None) -> None:
    if csrf_token is None or not hmac.compare_digest(
        hash_token(csrf_token), authenticated.sesion.csrf_hash
    ):
        raise CsrfError("CSRF_INVALIDO")


def logout(session: Session, authenticated: AuthenticatedSession) -> None:
    authenticated.sesion.revocada_en = utc_now()
    session.flush()
