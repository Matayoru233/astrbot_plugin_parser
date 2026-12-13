import hmac
import secrets
import string
import time

_HMAC_KEY = b"LFEJGJJOKCEHODNMNFIKKONFBKIHJFKB"
_NONCE_CHARS = string.digits + string.ascii_letters
_GUEST_ID = "-1"


def guest_query(path: str, link_id: str) -> dict[str, str | int]:
    """Build the query for a guest request.

    Args:
        path: Guest API path.
        link_id: Post ID or share ID accepted by the endpoint.

    Returns:
        Query parameters with the guest signature and device fields.
    """
    timestamp = int(time.time())
    device_id = secrets.token_hex(8)
    message = f"{path.rstrip('/')}/{timestamp}{device_id}{_GUEST_ID}".encode()
    checksum = 0xFFFFFFFF
    for byte in hmac.digest(_HMAC_KEY, message, "sha512"):
        checksum ^= byte
        for _ in range(8):
            checksum = (checksum >> 1) ^ (0x88A4B5A0 if checksum & 1 else 0)

    return {
        "link_id": link_id,
        "version": "1.3.396",
        "imei": device_id,
        "nonce": "".join(secrets.choice(_NONCE_CHARS) for _ in range(32)),
        "hkey": f"{checksum ^ 0xFFFFFFFF:08X}",
        "os_type": "Android",
        "x_os_type": "Android",
        "_time": timestamp,
        "x_app": "heybox",
    }
