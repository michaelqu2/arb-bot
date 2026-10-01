"""
Request signing. We can't check against Kalshi's real verifier here, so we
generate a throwaway RSA key, sign with the module, and verify with the
matching public key using the exact PSS/SHA-256 parameters Kalshi documents.
"""

import base64

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from bot import kalshi_auth
from bot.kalshi_auth import KalshiAuthError


@pytest.fixture
def keypair(tmp_path):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    path = tmp_path / "kalshi_key.pem"
    path.write_bytes(pem)
    return key, path


def test_sign_output_verifies_with_the_public_key(keypair):
    key, _ = keypair
    message = "1700000000000GET/trade-api/ws/v2"
    sig_b64 = kalshi_auth.sign(key, message)

    key.public_key().verify(
        base64.b64decode(sig_b64),
        message.encode(),
        padding.PSS(mgf=padding.MGF1(hashes.SHA256()),
                    salt_length=padding.PSS.DIGEST_LENGTH),
        hashes.SHA256(),
    )


def test_auth_headers_shape_and_signed_message(keypair):
    key, _ = keypair
    headers = kalshi_auth.auth_headers(
        "GET", "/trade-api/ws/v2",
        key_id="abc-123", private_key=key, timestamp_ms=1700000000000)

    assert headers["KALSHI-ACCESS-KEY"] == "abc-123"
    assert headers["KALSHI-ACCESS-TIMESTAMP"] == "1700000000000"

    # signature must be over timestamp + METHOD + path, in that order
    key.public_key().verify(
        base64.b64decode(headers["KALSHI-ACCESS-SIGNATURE"]),
        b"1700000000000GET/trade-api/ws/v2",
        padding.PSS(mgf=padding.MGF1(hashes.SHA256()),
                    salt_length=padding.PSS.DIGEST_LENGTH),
        hashes.SHA256(),
    )


def test_load_private_key_reads_a_pem(keypair):
    _, path = keypair
    loaded = kalshi_auth.load_private_key(str(path))
    assert isinstance(loaded, rsa.RSAPrivateKey)


def test_missing_key_file_is_a_plain_error():
    with pytest.raises(KalshiAuthError, match="not found"):
        kalshi_auth.load_private_key("/no/such/key.pem")


def test_no_path_configured_is_a_plain_error(monkeypatch):
    monkeypatch.setattr("bot.config.KALSHI_PRIVATE_KEY_PATH", "")
    with pytest.raises(KalshiAuthError, match="KALSHI_PRIVATE_KEY_PATH"):
        kalshi_auth.load_private_key()


def test_non_rsa_key_is_rejected(tmp_path):
    from cryptography.hazmat.primitives.asymmetric import ed25519
    key = ed25519.Ed25519PrivateKey.generate()
    pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    path = tmp_path / "ed.pem"
    path.write_bytes(pem)
    with pytest.raises(KalshiAuthError, match="RSA"):
        kalshi_auth.load_private_key(str(path))


def test_missing_key_id_is_a_plain_error(keypair, monkeypatch):
    key, _ = keypair
    monkeypatch.setattr("bot.config.KALSHI_API_KEY_ID", "")
    with pytest.raises(KalshiAuthError, match="key id"):
        kalshi_auth.auth_headers("GET", "/trade-api/ws/v2", private_key=key)


def test_signature_changes_with_timestamp(keypair):
    key, _ = keypair
    h1 = kalshi_auth.auth_headers("GET", "/x", key_id="k", private_key=key,
                                  timestamp_ms=1)
    h2 = kalshi_auth.auth_headers("GET", "/x", key_id="k", private_key=key,
                                  timestamp_ms=2)
    # PSS is randomized anyway, but the signed message differs too
    assert h1["KALSHI-ACCESS-SIGNATURE"] != h2["KALSHI-ACCESS-SIGNATURE"]
