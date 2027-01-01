"""
auth.py — Security and authentication helpers using only the Python stdlib.

Provides:
- HMAC-SHA256 signed HttpOnly session cookies validated against ADMIN_USERNAME / ADMIN_PASSWORD.
- Domain-separated signed tokens for session, pre-login CSRF, OAuth state, and expiring onboarding links.
- Session-bound CSRF token generation and verification for admin POST forms.
- In-memory sliding-window rate limiting for POST /login.
- SSRF validation for CRM destination URLs.
"""
from __future__ import annotations

import base64
from collections import deque
import hashlib
import hmac
import ipaddress
import logging
import os
import re
import secrets
import socket
import threading
import time
from typing import TYPE_CHECKING, Optional
from urllib.parse import urlparse

if TYPE_CHECKING:
    from fastapi import Request

logger = logging.getLogger(__name__)

# Cookie names
COOKIE_NAME = "mlh_session"
LOGIN_CSRF_COOKIE = "mlh_login_csrf"
OAUTH_STATE_COOKIE = "mlh_oauth_state"
ONBOARD_BINDING_COOKIE = "mlh_onboard_bind"

# Admin credentials
ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "admin")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")

# Session signing secret
_SESSION_SECRET = os.getenv("SESSION_SECRET", "")
SESSION_SECRET_IS_EPHEMERAL = False
if not _SESSION_SECRET:
    _SESSION_SECRET = secrets.token_hex(32)
    SESSION_SECRET_IS_EPHEMERAL = True
    logger.warning(
        "SESSION_SECRET não definido — usando chave temporária (sessões e links de "
        "onboarding serão invalidados ao reiniciar ou entre múltiplos workers)."
    )


def _int_env(name: str, default: int, min_val: int, max_val: Optional[int] = None) -> int:
    try:
        val = int(os.getenv(name, str(default)))
    except ValueError:
        val = default
    if val < min_val:
        val = min_val
    if max_val is not None and val > max_val:
        val = max_val
    return val


def _bool_env(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


SESSION_MAX_AGE_SECONDS = _int_env("SESSION_MAX_AGE_HOURS", 24, 1, 24 * 30) * 3600
ONBOARD_LINK_TTL_HOURS = _int_env("ONBOARD_LINK_TTL_HOURS", 72, 1, 24 * 30)
OAUTH_STATE_TTL_SECONDS = _int_env("OAUTH_STATE_TTL_SECONDS", 900, 60, 3600)
ONBOARD_SESSION_TTL_MINUTES = _int_env("ONBOARD_SESSION_TTL_MINUTES", 15, 2, 60)

TRUST_PROXY_HEADERS = _bool_env("TRUST_PROXY_HEADERS", False)

# Login rate limit defaults: 10 failed attempts per 15 minutes per IP
LOGIN_RATE_LIMIT_MAX = _int_env("LOGIN_RATE_LIMIT_MAX", 10, 1, 1000)
LOGIN_RATE_LIMIT_WINDOW_SECONDS = _int_env("LOGIN_RATE_LIMIT_WINDOW_SECONDS", 900, 60, 86400)

# SSRF protection defaults for CRM URLs
ALLOW_PRIVATE_CRM_URLS = _bool_env("ALLOW_PRIVATE_CRM_URLS", False)
ALLOWED_PRIVATE_CRM_HOSTS = {
    host.strip().lower()
    for host in os.getenv("ALLOWED_PRIVATE_CRM_HOSTS", "").split(",")
    if host.strip()
}

_HOST_HEADER_RE = re.compile(r"^[a-zA-Z0-9.-]+(?::\d{1,5})?$")
_BLOCKED_HOST_SUFFIXES = (".localhost", ".local", ".internal", ".home.arpa")
_BLOCKED_HOST_EXACT = {
    "localhost",
    "localhost.localdomain",
    "metadata.google.internal",
    "metadata",
}

# Sliding-window login failure tracker
_rate_lock = threading.Lock()
_login_failures: dict[str, deque[float]] = {}
_MAX_TRACKED_IPS = 10000


# ---------------------------------------------------------------------------
# Signed token primitives (domain-separated HMAC-SHA256)
# ---------------------------------------------------------------------------

def _sign(purpose: str, payload_b64: str) -> str:
    msg = f"{purpose}:{payload_b64}".encode("utf-8")
    return hmac.new(
        _SESSION_SECRET.encode("utf-8"),
        msg,
        hashlib.sha256,
    ).hexdigest()


def _pack_signed(purpose: str, data: str, ttl_seconds: int) -> str:
    expires_at = int(time.time()) + ttl_seconds
    nonce = secrets.token_hex(8)
    raw = f"{expires_at}:{nonce}:{data}".encode("utf-8")
    payload_b64 = base64.urlsafe_b64encode(raw).decode("ascii")
    sig = _sign(purpose, payload_b64)
    return f"{payload_b64}.{sig}"


def _unpack_signed(purpose: str, token: Optional[str]) -> Optional[str]:
    if not token or "." not in token:
        return None
    payload_b64, sig = token.rsplit(".", 1)
    expected_sig = _sign(purpose, payload_b64)
    if not hmac.compare_digest(sig, expected_sig):
        return None
    try:
        raw = base64.urlsafe_b64decode(payload_b64.encode("ascii")).decode("utf-8")
        expires_str, _nonce, data = raw.split(":", 2)
        if int(expires_str) < int(time.time()):
            return None
        return data
    except (ValueError, UnicodeDecodeError):
        return None


# ---------------------------------------------------------------------------
# Admin credentials & session cookies
# ---------------------------------------------------------------------------

def is_configured() -> bool:
    """Returns True if ADMIN_PASSWORD has been set in the environment."""
    return bool(ADMIN_PASSWORD)


def verify_credentials(username: str, password: str) -> bool:
    """Timing-safe verification of username and password against env vars."""
    if not is_configured():
        logger.error("ADMIN_PASSWORD não está configurado no ambiente.")
        return False
    user_ok = hmac.compare_digest(username.strip(), ADMIN_USERNAME)
    pass_ok = hmac.compare_digest(password, ADMIN_PASSWORD)
    return user_ok and pass_ok


def create_session_token(username: str) -> str:
    """Creates a signed, expiring session token with a random per-login nonce."""
    return _pack_signed("session", username, SESSION_MAX_AGE_SECONDS)


def verify_session_token(token: Optional[str]) -> Optional[str]:
    """Validates a session token and returns the username, or None if invalid/expired."""
    return _unpack_signed("session", token)


def get_current_user(request: Request) -> Optional[str]:
    """Returns the authenticated username from the request cookie, or None."""
    token = request.cookies.get(COOKIE_NAME)
    return verify_session_token(token)


# ---------------------------------------------------------------------------
# CSRF tokens (authenticated panel + pre-login double-submit)
# ---------------------------------------------------------------------------

def csrf_for_session(session_token: Optional[str]) -> str:
    """Derives a deterministic, session-bound CSRF token via HMAC."""
    if not session_token or not verify_session_token(session_token):
        return ""
    return hmac.new(
        _SESSION_SECRET.encode("utf-8"),
        f"csrf:{session_token}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def verify_session_csrf(request: Request, submitted_token: Optional[str]) -> bool:
    """Verifies a CSRF token against the authenticated user's session cookie."""
    if not submitted_token:
        return False
    expected = csrf_for_session(request.cookies.get(COOKIE_NAME))
    if not expected:
        return False
    return hmac.compare_digest(submitted_token, expected)


def create_login_csrf_token() -> str:
    """Creates a signed pre-login CSRF token for the login form."""
    return _pack_signed("login_csrf", "login", 3600)


def verify_login_csrf(cookie_token: Optional[str], submitted_token: Optional[str]) -> bool:
    """Validates the pre-login double-submit CSRF token."""
    if not cookie_token or not submitted_token:
        return False
    if not hmac.compare_digest(cookie_token, submitted_token):
        return False
    return _unpack_signed("login_csrf", cookie_token) == "login"


# ---------------------------------------------------------------------------
# Signed OAuth state & expiring onboarding links
# ---------------------------------------------------------------------------

def create_oauth_state(flow: str, subject: str, ttl_seconds: int = OAUTH_STATE_TTL_SECONDS) -> str:
    """Creates a signed anti-CSRF OAuth state token ('admin' or 'onboard')."""
    if flow not in ("admin", "onboard"):
        raise ValueError("Invalid OAuth flow")
    return _pack_signed("oauth_state", f"{flow}|{subject}", ttl_seconds)


def verify_oauth_state(state: Optional[str]) -> Optional[tuple[str, str]]:
    """Validates a signed OAuth state token and returns (flow, subject) or None."""
    data = _unpack_signed("oauth_state", state)
    if not data or "|" not in data:
        return None
    flow, subject = data.split("|", 1)
    if flow not in ("admin", "onboard") or not subject:
        return None
    return flow, subject


def create_onboard_token(mapping_id: str, ttl_hours: Optional[int] = None) -> str:
    """Creates a signed, expiring token for a client onboarding link."""
    hours = ttl_hours if ttl_hours is not None else ONBOARD_LINK_TTL_HOURS
    return _pack_signed("onboard_link", mapping_id, max(1, hours) * 3600)


def verify_onboard_token(token: Optional[str]) -> Optional[str]:
    """Validates a client onboarding link token and returns the mapping_id or None."""
    return _unpack_signed("onboard_link", token)


def create_onboard_binding() -> str:
    """Creates a random browser-binding secret for the onboarding page selector."""
    return secrets.token_urlsafe(24)


# ---------------------------------------------------------------------------
# Login rate limiter (in-memory sliding window per IP)
# ---------------------------------------------------------------------------

def get_client_ip(request: Request) -> str:
    """Extracts the client IP for direct Nginx reverse proxy when TRUST_PROXY_HEADERS=true."""
    if TRUST_PROXY_HEADERS:
        real_ip = request.headers.get("x-real-ip", "").strip()
        if real_ip:
            return real_ip
        xff = request.headers.get("x-forwarded-for", "").strip()
        if xff:
            last_ip = xff.split(",")[-1].strip()
            if last_ip:
                return last_ip
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


def _prune_window(dq: deque[float], now: float) -> None:
    cutoff = now - LOGIN_RATE_LIMIT_WINDOW_SECONDS
    while dq and dq[0] <= cutoff:
        dq.popleft()


def check_login_rate_limit(ip: str) -> tuple[bool, int]:
    """Checks whether an IP is allowed to attempt login. Returns (allowed, retry_after_seconds)."""
    now = time.monotonic()
    with _rate_lock:
        dq = _login_failures.get(ip)
        if not dq:
            return True, 0
        _prune_window(dq, now)
        if not dq:
            _login_failures.pop(ip, None)
            return True, 0
        if len(dq) >= LOGIN_RATE_LIMIT_MAX:
            retry_after = int(max(1, LOGIN_RATE_LIMIT_WINDOW_SECONDS - (now - dq[0])))
            return False, retry_after
        return True, 0


def record_failed_login(ip: str) -> None:
    """Records a failed login attempt for the given IP."""
    now = time.monotonic()
    with _rate_lock:
        if ip not in _login_failures and len(_login_failures) >= _MAX_TRACKED_IPS:
            # Evict stale entries first to prevent unbounded memory growth
            stale = [
                k for k, v in _login_failures.items()
                if not v or (now - v[-1]) > LOGIN_RATE_LIMIT_WINDOW_SECONDS
            ]
            for k in stale:
                _login_failures.pop(k, None)
            if len(_login_failures) >= _MAX_TRACKED_IPS:
                oldest_key = next(iter(_login_failures))
                _login_failures.pop(oldest_key, None)

        dq = _login_failures.setdefault(ip, deque())
        _prune_window(dq, now)
        dq.append(now)


def clear_login_failures(ip: str) -> None:
    """Clears recorded failed login attempts after a successful login."""
    with _rate_lock:
        _login_failures.pop(ip, None)


# ---------------------------------------------------------------------------
# Request & URL security helpers (HTTPS, redirects, host header, SSRF)
# ---------------------------------------------------------------------------

def is_https_request(request: Request) -> bool:
    """Detects whether the request arrived over HTTPS (optionally via trusted proxy headers)."""
    public_url = os.getenv("PUBLIC_URL", "")
    if public_url.startswith("https://"):
        return True
    if TRUST_PROXY_HEADERS:
        proto = request.headers.get("x-forwarded-proto", "")
        if proto:
            return proto.split(",")[0].strip().lower() == "https"
    return request.url.scheme == "https"


def is_valid_host_header(host: str) -> bool:
    """Validates a hostname[:port] value to prevent Host header injection."""
    if not host or len(host) > 255:
        return False
    return bool(_HOST_HEADER_RE.match(host))


def safe_next_url(next_url: Optional[str]) -> str:
    """Allows only local relative redirects to prevent open-redirect attacks."""
    if not next_url:
        return "/"
    next_url = next_url.strip()
    if next_url.startswith("/") and not next_url.startswith("//") and "\\" not in next_url:
        return next_url
    return "/"


def _is_public_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        ip_obj = ip_obj.ipv4_mapped
    return (
        ip_obj.is_global
        and not ip_obj.is_private
        and not ip_obj.is_loopback
        and not ip_obj.is_link_local
        and not ip_obj.is_multicast
        and not ip_obj.is_reserved
        and not ip_obj.is_unspecified
    )


def validate_crm_url(raw_url: str, *, require_dns_resolution: bool = False) -> str:
    """
    Validates a CRM destination URL against SSRF risks.
    Raises ValueError with a user-facing Portuguese message if invalid or blocked.
    """
    url = (raw_url or "").strip()
    if not url:
        raise ValueError("URL do CRM é obrigatória.")

    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("A URL do CRM deve começar com http:// ou https://.")
    if not parsed.hostname:
        raise ValueError("A URL do CRM precisa conter um domínio ou endereço válido.")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("A URL do CRM não deve conter usuário/senha embutidos.")

    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Porta inválida na URL do CRM.") from exc
    if port is not None and not (1 <= port <= 65535):
        raise ValueError("Porta inválida na URL do CRM.")

    hostname = parsed.hostname.lower().rstrip(".")

    if ALLOW_PRIVATE_CRM_URLS or hostname in ALLOWED_PRIVATE_CRM_HOSTS:
        return url

    if hostname in _BLOCKED_HOST_EXACT or any(
        hostname.endswith(suffix) for suffix in _BLOCKED_HOST_SUFFIXES
    ):
        raise ValueError(
            "URLs locais ou de metadados internos não são permitidas. "
            "Configure ALLOWED_PRIVATE_CRM_HOSTS ou ALLOW_PRIVATE_CRM_URLS se precisar enviar para rede privada."
        )

    # Check IP literal
    try:
        ip_literal = ipaddress.ip_address(hostname)
    except ValueError:
        ip_literal = None

    if ip_literal is not None:
        if not _is_public_ip(ip_literal):
            raise ValueError(
                "Endereços IP privados, locais ou reservados não são permitidos na URL do CRM. "
                "Configure ALLOWED_PRIVATE_CRM_HOSTS ou ALLOW_PRIVATE_CRM_URLS se necessário."
            )
        return url

    # Block single-label internal hostnames (e.g., Docker service names like 'mongo' or 'redis')
    if "." not in hostname:
        raise ValueError(
            "Hostnames internos sem domínio público não são permitidos na URL do CRM. "
            "Adicione o host em ALLOWED_PRIVATE_CRM_HOSTS se for um serviço interno autorizado."
        )

    # Resolve DNS and verify all resulting IPs are public
    try:
        addr_infos = socket.getaddrinfo(hostname, port or 80, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        if require_dns_resolution:
            raise ValueError(f"Não foi possível resolver o host da URL do CRM: {hostname}") from exc
        return url

    for _family, _type, _proto, _canonname, sockaddr in addr_infos:
        resolved_ip_str = sockaddr[0]
        try:
            resolved_ip = ipaddress.ip_address(resolved_ip_str)
        except ValueError:
            continue
        if not _is_public_ip(resolved_ip):
            raise ValueError(
                "O domínio informado resolve para um IP privado ou reservado e foi bloqueado por segurança."
            )

    return url
