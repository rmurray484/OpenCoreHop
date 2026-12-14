import hashlib
import hmac
import logging
import time
from typing import Callable, Dict, Optional

import jwt

logger = logging.getLogger(__name__)

# OpenCoreHop: a browser that asks for it at login stays signed in this many days
# without opening the console (security.remember_days), and never more than the
# second figure whatever the setting says.
DEFAULT_REMEMBER_DAYS = 30
MAX_REMEMBER_DAYS = 90


def clamp_remember_days(value) -> int:
    """The configured remember_days as a whole number of days from 0 to MAX_REMEMBER_DAYS."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    if value != value or value <= 0:  # NaN, zero, negative
        return 0
    return int(min(value, MAX_REMEMBER_DAYS))


class JWTHandler:
    def __init__(
        self,
        secret: str,
        expiry_minutes: int = 15,
        remember_days: int = 0,
        credential_state: Optional[Callable[[], Optional[str]]] = None,
    ):
        self.secret = secret
        self.expiry_minutes = expiry_minutes
        # OpenCoreHop: how long a browser that asked to stay signed in may come
        # back with an expired token and be given a new one. 0: never.
        self.remember_days = clamp_remember_days(remember_days)
        # When supplied, every token is bound to the admin credential state it
        # was issued under and stops verifying as soon as that state changes.
        self._credential_state = credential_state

    def resume_deadline(self, now: Optional[int] = None) -> Optional[int]:
        """Until when a token made now may be renewed after it expired; None when never."""
        if self.remember_days <= 0:
            return None
        return int(time.time() if now is None else now) + self.remember_days * 86400

    def _credential_binding(self) -> str:
        try:
            state = self._credential_state()
        except Exception:
            state = None
        # "No admin credential" is a state of its own: nobody can log in under
        # it, and a token minted there stops verifying once a password is set.
        # The NUL keeps both inputs disjoint from any HS256 signing input.
        message = (
            b"web-jwt-credential\0" + state.encode()
            if isinstance(state, str) and state
            else b"web-jwt-no-credential\0"
        )
        key = self.secret if isinstance(self.secret, bytes) else str(self.secret).encode()
        return hmac.new(key, message, hashlib.sha256).hexdigest()

    def create_jwt(self, username: str, client_id: str, resume_until: Optional[int] = None) -> str:

        now = int(time.time())
        expiry = now + (self.expiry_minutes * 60)

        payload = {"sub": username, "exp": expiry, "iat": now, "client_id": client_id}
        if resume_until is not None:
            payload["resume"] = int(resume_until)
        if self._credential_state is not None:
            payload["cred"] = self._credential_binding()

        token = jwt.encode(payload, self.secret, algorithm="HS256")
        logger.info(f"Created JWT for user '{username}' with client_id '{client_id[:8]}...'")
        return token

    def verify_jwt(self, token: str) -> Optional[Dict]:
        try:
            payload = jwt.decode(token, self.secret, algorithms=["HS256"])
        except jwt.ExpiredSignatureError:
            logger.warning("JWT token expired")
            return None
        except jwt.InvalidTokenError as e:
            logger.warning(f"Invalid JWT token: {e}")
            return None
        if not self._issued_under_current_credential(payload):
            return None
        return payload

    def _issued_under_current_credential(self, payload: Dict) -> bool:
        """False for a token issued before the admin credential last changed."""
        if self._credential_state is None:
            return True
        presented = payload.get("cred")
        if type(presented) is not str or not hmac.compare_digest(
            presented.encode(), self._credential_binding().encode()
        ):
            logger.warning("JWT was issued under a different admin credential")
            return False
        return True

    def verify_for_refresh(self, token: str, client_id: str = "") -> Optional[Dict]:
        """The payload of a token that may be exchanged for a new one, or None.

        A token still valid is taken as it always was. OpenCoreHop: an expired
        one is taken too when the browser asked to stay signed in at login and
        comes back in time. A console left open on a computer that went to sleep
        woke up with an expired token, which nothing could renew: its owner had
        to sign in again every morning.

        An expired token opens nothing else: every other request still needs a
        valid one. It is renewed only when all of this holds:
        - its signature is ours;
        - it carries the deadline given at login ("resume"), not yet passed;
        - that deadline is no further away than remember_days allows today, so
          lowering the setting, or turning it off, cuts the waiting ones short;
        - it comes from the browser it was made for (same client_id);
        - it was issued under the admin password of today: a password change
          ends the sessions that wait, expired or not.
        """
        try:
            payload = jwt.decode(
                token, self.secret, algorithms=["HS256"], options={"verify_exp": False}
            )
        except jwt.InvalidTokenError as e:
            logger.warning(f"Invalid JWT token: {e}")
            return None

        now = time.time()
        expiry = payload.get("exp")
        if isinstance(expiry, bool) or not isinstance(expiry, (int, float)):
            logger.warning("Invalid JWT token: no expiry")
            return None
        if now < expiry:
            return self.verify_jwt(token)  # still valid: the ordinary check, whole
        if not self._issued_under_current_credential(payload):
            return None

        deadline = payload.get("resume")
        limit = self.resume_deadline(now)
        token_client = payload.get("client_id")
        resumable = (
            limit is not None
            and not isinstance(deadline, bool)
            and isinstance(deadline, (int, float))
            and now <= deadline <= limit
            and isinstance(token_client, str)
            and bool(token_client)
            and isinstance(client_id, str)
            and hmac.compare_digest(token_client.encode(), client_id.encode())
        )
        if not resumable:
            logger.warning("JWT token expired")
            return None
        logger.info(
            "Expired JWT accepted for renewal: this browser stays signed in "
            f"(expired {int((now - expiry) // 60)} min ago)"
        )
        return dict(payload, resumed=True)
