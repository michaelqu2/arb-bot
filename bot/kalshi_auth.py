"""
Kalshi API-key request signing.

Kalshi authenticates every private request (WebSocket connections and, later,
order placement) the same way: an RSA key pair. You upload the *public* half
to Kalshi and keep the *private* half in a file on this machine. Each request
carries three headers:

    KALSHI-ACCESS-KEY        your key id (a UUID Kalshi shows once)
    KALSHI-ACCESS-TIMESTAMP  current time in milliseconds
    KALSHI-ACCESS-SIGNATURE  RSA-PSS-SHA256 signature of
                             (timestamp + HTTP_METHOD + PATH), base64

The signed PATH is the request path only, no host and no query string. For a
WebSocket connection that path is "/trade-api/ws/v2".

Never put the private key (or the key id) in the repo. Point at them with the
KALSHI_PRIVATE_KEY_PATH / KALSHI_API_KEY_ID environment variables, with the
key file living somewhere outside this folder.
"""

import base64
import time
from pathlib import Path

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from . import config


class KalshiAuthError(RuntimeError):
    """Missing / unreadable credentials, or a key of the wrong type."""


def load_private_key(path: str | None = None):
    """
    Read the RSA private key from `path` (defaults to
    config.KALSHI_PRIVATE_KEY_PATH). `~` is expanded. Raises KalshiAuthError
    with a plain-English reason if it can't.
    """
    path = path or config.KALSHI_PRIVATE_KEY_PATH
    if not path:
        raise KalshiAuthError(
            "No Kalshi private key configured. Set the KALSHI_PRIVATE_KEY_PATH "
            "environment variable to the .pem/.key file Kalshi gave you.")

    key_file = Path(path).expanduser()
    if not key_file.is_file():
        raise KalshiAuthError(f"Kalshi private key file not found: {key_file}")

    try:
        key = serialization.load_pem_private_key(key_file.read_bytes(),
                                                password=None)
    except Exception as e:  # noqa: BLE001 - surface any parse failure plainly
        raise KalshiAuthError(
            f"Could not read {key_file} as an unencrypted PEM private key: {e}")

    if not isinstance(key, rsa.RSAPrivateKey):
        raise KalshiAuthError(
            "Kalshi API keys are RSA; this file is a "
            f"{type(key).__name__}. Re-download the key from Kalshi.")
    return key


def sign(private_key, message: str) -> str:
    """
    RSA-PSS(SHA-256, MGF1-SHA-256, salt length = digest length) over `message`,
    returned base64-encoded — the exact scheme Kalshi verifies against.
    """
    signature = private_key.sign(
        message.encode("utf-8"),
        padding.PSS(mgf=padding.MGF1(hashes.SHA256()),
                    salt_length=padding.PSS.DIGEST_LENGTH),
        hashes.SHA256(),
    )
    return base64.b64encode(signature).decode("ascii")


def auth_headers(method: str, path: str, *, key_id: str | None = None,
                 private_key=None, timestamp_ms: int | None = None) -> dict:
    """
    The three KALSHI-ACCESS-* headers for a request.

    method: "GET", "POST", ...
    path:   request path only, e.g. "/trade-api/ws/v2" — no host, no query.
    key_id / private_key: override the configured credentials (used in tests).
    timestamp_ms: override the clock (used in tests).
    """
    key_id = key_id or config.KALSHI_API_KEY_ID
    if not key_id:
        raise KalshiAuthError(
            "No Kalshi key id configured. Set the KALSHI_API_KEY_ID "
            "environment variable to the key id Kalshi showed you.")
    if private_key is None:
        private_key = load_private_key()
    if timestamp_ms is None:
        timestamp_ms = int(time.time() * 1000)

    ts = str(timestamp_ms)
    message = ts + method.upper() + path
    return {
        "KALSHI-ACCESS-KEY": key_id,
        "KALSHI-ACCESS-SIGNATURE": sign(private_key, message),
        "KALSHI-ACCESS-TIMESTAMP": ts,
    }
