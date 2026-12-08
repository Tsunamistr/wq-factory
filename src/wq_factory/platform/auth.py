"""WorldQuant BRAIN authentication."""

from __future__ import annotations

import base64
import json
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from ..logging import get_logger

logger = get_logger("platform.auth")


class AuthenticationError(RuntimeError):
    pass


class BiometricAuthRequired(AuthenticationError):
    def __init__(self, url: str):
        self.url = url
        super().__init__(f"Biometric authentication required: {url}")


@dataclass(frozen=True)
class Credentials:
    email: str
    password: str


def load_credentials(path: Path) -> Credentials:
    """Load credentials from the dedicated JSON file.

    Environment variables are used as a fallback for tests/deployment.
    """
    email = os.environ.get("BRAIN_CREDENTIAL_EMAIL", "").strip()
    password = os.environ.get("BRAIN_CREDENTIAL_PASSWORD", "")
    if email and password:
        return Credentials(email=email, password=password)

    if not path.exists():
        raise AuthenticationError(f"Credentials file not found: {path}")

    with path.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    email = str(data.get("email") or "").strip()
    password = str(data.get("password") or "")
    if not email or not password:
        raise AuthenticationError(f"Credentials file is missing email/password: {path}")
    return Credentials(email=email, password=password)


class Authenticator:
    """Owns a requests.Session and keeps it authenticated.

    Multiple worker threads each have their own requests.Session, but they
    share the login cookie cache. This avoids invalidating each other's
    sessions with repeated POST /authentication calls.
    """

    _login_lock = threading.Lock()
    _cookie_cache: dict[str, str] = {}
    _last_login: float = 0.0
    _cache_seconds: float = 300.0

    def __init__(self, base_url: str, credentials: Credentials, timeout: float = 30.0):
        self.base_url = base_url.rstrip("/")
        self.credentials = credentials
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": "wq-factory/0.1"})
        # A proxy or VPN can drop idle keep-alive sockets without the client
        # noticing, leaving them stranded in CLOSE-WAIT. urllib3 would then
        # hand a dead socket to the next request and the thread blocks forever
        # (observed: sim_worker stalled for 3h with 5 CLOSE-WAIT sockets).
        # An HTTPAdapter with retries plus a bounded pool ages connections out.
        adapter = HTTPAdapter(
            pool_connections=8,
            pool_maxsize=8,
            max_retries=Retry(
                total=0,           # retries are handled in PlatformClient
                connect=0,
                read=0,
                redirect=0,
                status=0,
            ),
            pool_block=False,
        )
        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)

    def _basic_header(self) -> str:
        raw = f"{self.credentials.email}:{self.credentials.password}".encode("utf-8")
        return "Basic " + base64.b64encode(raw).decode("ascii")

    def login(self, force: bool = False) -> None:
        with self._login_lock:
            # Reuse a recent cookie instead of creating a new platform session.
            # On a 401 storm, the first thread refreshes the cookie and the
            # others reuse it instead of logging in again.
            cache_window = 5.0 if force else self._cache_seconds
            if self._cookie_cache and (time.time() - self._last_login) < cache_window:
                # Clear first: repeatedly setting the same cookie name on a
                # session that already has it creates duplicates, and requests
                # then raises "There are multiple cookies with name, 't'".
                self.session.cookies.clear()
                for name, value in self._cookie_cache.items():
                    self.session.cookies.set(name, value)
                return

            url = f"{self.base_url}/authentication"
            logger.info("Authenticating as %s", self.credentials.email)
            self.session.cookies.clear()
            response = self.session.post(
                url,
                headers={"Authorization": self._basic_header()},
                timeout=self.timeout,
            )
            if response.status_code in (200, 201):
                Authenticator._cookie_cache = {
                    cookie.name: cookie.value for cookie in self.session.cookies
                }
                Authenticator._last_login = time.time()
                logger.info("Authentication successful")
                return

        if response.status_code == 401:
            www_auth = response.headers.get("WWW-Authenticate", "")
            location = response.headers.get("Location")
            if www_auth == "persona" and location:
                raise BiometricAuthRequired(location)
            raise AuthenticationError("Incorrect email or password")

        raise AuthenticationError(
            f"Authentication failed: HTTP {response.status_code}: {response.text[:200]}"
        )

    def expiry_seconds(self) -> int:
        """Return seconds until token expiry, or 0 if unknown/expired."""
        try:
            response = self.session.get(f"{self.base_url}/authentication", timeout=self.timeout)
            if response.status_code != 200:
                return 0
            data = response.json()
            return int(data.get("token", {}).get("expiry", 0) or 0)
        except Exception:
            return 0

    def is_authenticated(self) -> bool:
        # A successful login stores the session cookie; trust it until the
        # server returns 401 (which triggers re-authentication).
        if self.session.cookies.get("t"):
            return True
        try:
            response = self.session.get(f"{self.base_url}/authentication", timeout=self.timeout)
            if response.status_code != 200:
                return False
            data = response.json()
            return bool(data.get("token", {}).get("expiry"))
        except Exception:
            return False

    def ensure_authenticated(self) -> None:
        try:
            if not self.is_authenticated():
                self.login()
        except requests.exceptions.CookieConflictError:
            # A corrupted cookie jar must be rebuilt, not reused.
            self.session.cookies.clear()
            self.login(force=True)
