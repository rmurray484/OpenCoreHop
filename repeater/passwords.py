"""Password comparison shared by every login and password check."""

import hmac


# MeshCore keeps a password in char[16] and a client sends at most 15 bytes
# (BaseChatMesh::sendLogin): a longer one would only ever be its first 15.
PASSWORD_MAX_BYTES = 15


def validate_password(value, path="password"):
    """Raise ValueError for a password that cannot travel whole by radio.

    The same rule as openHop's (their pull request 659): 15 UTF-8 bytes at
    most, no NUL. Empty means "no password" and is left to the caller.
    """
    if value is None or value == "":
        return
    if type(value) is not str:
        raise ValueError(f"{path}: password must be text")
    try:
        valid = len(value.encode("utf-8")) <= PASSWORD_MAX_BYTES and "\0" not in value
    except UnicodeError:
        valid = False
    if not valid:
        raise ValueError(f"{path}: password must fit within 15 UTF-8 bytes and contain no NUL")


def password_matches(password, stored_password) -> bool:
    if not stored_password:
        return False
    if isinstance(password, str) and isinstance(stored_password, str):
        return hmac.compare_digest(
            password.encode("utf-8", errors="surrogatepass"),
            stored_password.encode("utf-8", errors="surrogatepass"),
        )
    if isinstance(password, (bytes, bytearray)) and isinstance(stored_password, (bytes, bytearray)):
        return hmac.compare_digest(password, stored_password)
    # Preserve equality for legacy non-text configuration values.
    return password == stored_password
