import hmac
import logging
import time
from typing import Dict, Optional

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
    def __init__(self, secret: str, expiry_minutes: int = 15, remember_days: int = 0):
        self.secret = secret
        self.expiry_minutes = expiry_minutes
        # OpenCoreHop: how long a browser that asked to stay signed in may come
        # back with an expired token and be given a new one. 0: never.
        self.remember_days = clamp_remember_days(remember_days)

    def resume_deadline(self, now: Optional[int] = None) -> Optional[int]:
        """Until when a token made now may be renewed after it expired; None when never."""
        if self.remember_days <= 0:
            return None
        return int(time.time() if now is None else now) + self.remember_days * 86400

    def create_jwt(self, username: str, client_id: str, resume_until: Optional[int] = None) -> str:

        now = int(time.time())
        expiry = now + (self.expiry_minutes * 60)

        payload = {"sub": username, "exp": expiry, "iat": now, "client_id": client_id}
        if resume_until is not None:
            payload["resume"] = int(resume_until)

        token = jwt.encode(payload, self.secret, algorithm="HS256")
        logger.info(f"Created JWT for user '{username}' with client_id '{client_id[:8]}...'")
        return token

    def verify_jwt(self, token: str) -> Optional[Dict]:
        try:
            payload = jwt.decode(token, self.secret, algorithms=["HS256"])
            return payload
        except jwt.ExpiredSignatureError:
            logger.warning("JWT token expired")
            return None
        except jwt.InvalidTokenError as e:
            logger.warning(f"Invalid JWT token: {e}")
            return None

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
        - it comes from the browser it was made for (same client_id).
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
            return payload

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
