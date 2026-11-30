"""Signing test vectors (WP0.4 acceptance) and signer behaviour.

No private key is committed: the Ed25519 vector uses the public RFC 8032 test
key, and the RSA vector is a public key plus a signature made once with a
throwaway key that was then discarded.
"""

import base64

import pytest
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, padding, rsa

from kalshi_client.signer import (
    HEADER_KEY,
    HEADER_SIGNATURE,
    HEADER_TIMESTAMP,
    PSS_PADDING,
    Signer,
    message_to_sign,
)

# RFC 8032, section 7.1, TEST 1: a published test key, not a secret.
RFC8032_TEST1_SEED = bytes.fromhex(
    "9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60"  # gitleaks:allow
)
RFC8032_TEST1_SIGNATURE = (
    "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb8821590a33bacc61e39701cf9"
    "b46bd25bf5f0595bbe24655141438e7a100b"
)

VECTOR_TS = 1703123456789
VECTOR_MESSAGE = b"1703123456789GET/trade-api/v2/portfolio/balance"
ED25519_KALSHI_SIGNATURE = (
    "caolQIFa1fF7caKRpD82JbF1w9tsbGMzaRudHdnCIwVEkhfFIlzIy4HeCQTeFteU9o8UTOmEvwbutRb9MEJbAA=="
)

RSA_VECTOR_PUBLIC_KEY = b"""-----BEGIN PUBLIC KEY-----
MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEA3Kob1jCU6blE0/YtQJdE
Zq0qk/5cMp3QJsd9MwhCJFdbw5toJTr7HjR8Zu8HNBxP2gXVwLQmMznz3a9LdkUn
0V07nGFPdZ+ZClYUl+T0pOe70O7b4v0Xz/jFL1HSRqYesQEhuwGHI6JmBGZNb10D
r/vaBMdZZWbWJI4ykvUHvgQjHsmUoTXGC9M49ugKrUE4Mey8h1o+wQKwWTLTnsHv
BzFYdSAiiLPX7nH9MN1mrpIuTPxazSbQVgoivVYGvG3iV98Eqja+2jmKL7nmcpOf
l1tloG+ZWRpkPNj1XKcvdvLEVnWwqY7MGQCMpILlM29XexUn1jYeMfqqjKYbBzED
TwIDAQAB
-----END PUBLIC KEY-----
"""
RSA_VECTOR_SIGNATURE = (
    "FuJw6R8gFg/Irklkm4+NMS0g9HgdGTDGuhBMpLvP7m7RgfXgozwnb0D0M7a3u2qQ1wvaxOXHtkJLalZCebwB4cueHbV+"
    "8RcWW1nERodnD2WdEGySTlHtCE1lH3U9XFS/nYxROOHrBO7msHBbPJ2Y+oQCck36Td09VOyGqrVW9RhXbrKGJjEqkWBg"
    "1288Edvd4mVKu8fi++uhX60C7zQg+GNyWgCsLHi3mGQhnEs5KCZBxTl2fljRt5pq4WIFtJSHbI7j+J2RGsqZhVHIjZwx"
    "wrTKdxgbXkqejtrpZPwPRrnM7YGIZZ9AT6Ofn25IY4hg4GujWv3MtuplrbBV6nPE4A=="
)


def _rfc_key() -> ed25519.Ed25519PrivateKey:
    return ed25519.Ed25519PrivateKey.from_private_bytes(RFC8032_TEST1_SEED)


# --------------------------------------------------------------------- the message


def test_message_is_timestamp_method_path_without_query() -> None:
    msg = message_to_sign(VECTOR_TS, "get", "/trade-api/v2/portfolio/balance?limit=5&cursor=x")
    assert msg == VECTOR_MESSAGE


def test_message_from_full_url_uses_path_only() -> None:
    url = "https://external-api.demo.kalshi.co/trade-api/v2/portfolio/balance?limit=5"
    assert message_to_sign(VECTOR_TS, "GET", url) == VECTOR_MESSAGE


def test_websocket_message() -> None:
    assert message_to_sign(1, "GET", "/trade-api/ws/v2") == b"1GET/trade-api/ws/v2"


def test_path_must_start_at_api_root() -> None:
    with pytest.raises(ValueError, match="API root"):
        message_to_sign(1, "GET", "/portfolio/balance")


# --------------------------------------------------------------------- test vectors


def test_ed25519_library_matches_rfc8032() -> None:
    assert _rfc_key().sign(b"").hex() == RFC8032_TEST1_SIGNATURE


def test_ed25519_kalshi_vector() -> None:
    signer = Signer("key-id", _rfc_key(), clock_ms=lambda: VECTOR_TS)
    headers = signer.headers("GET", "/trade-api/v2/portfolio/balance?limit=5")
    assert headers == {
        HEADER_KEY: "key-id",
        HEADER_TIMESTAMP: str(VECTOR_TS),
        HEADER_SIGNATURE: ED25519_KALSHI_SIGNATURE,
    }


def test_rsa_pss_kalshi_vector_verifies_with_kalshi_parameters() -> None:
    public_key = serialization.load_pem_public_key(RSA_VECTOR_PUBLIC_KEY)
    assert isinstance(public_key, rsa.RSAPublicKey)
    signature = base64.b64decode(RSA_VECTOR_SIGNATURE)
    public_key.verify(signature, VECTOR_MESSAGE, PSS_PADDING, hashes.SHA256())
    # A different salt length (20, the old SHA-1 default: a common mistake) must not verify.
    wrong = padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=20)
    with pytest.raises(InvalidSignature):
        public_key.verify(signature, VECTOR_MESSAGE, wrong, hashes.SHA256())
    # Nor a different message.
    with pytest.raises(InvalidSignature):
        public_key.verify(signature, VECTOR_MESSAGE + b"?x", PSS_PADDING, hashes.SHA256())


# --------------------------------------------------------------------- round trips


def test_rsa_signer_round_trip() -> None:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    signer = Signer.from_pem("rsa-key", pem, clock_ms=lambda: 42)
    assert signer.key_type == "rsa"
    headers = signer.headers("POST", "/trade-api/v2/portfolio/events/orders")
    key.public_key().verify(
        base64.b64decode(headers[HEADER_SIGNATURE]),
        b"42POST/trade-api/v2/portfolio/events/orders",
        PSS_PADDING,
        hashes.SHA256(),
    )


def test_ed25519_signer_from_pem_round_trip() -> None:
    key = ed25519.Ed25519PrivateKey.generate()
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    signer = Signer.from_pem("ed-key", pem)
    assert signer.key_type == "ed25519"
    headers = signer.headers("GET", "/trade-api/ws/v2")
    ts = headers[HEADER_TIMESTAMP]
    assert ts.isdigit() and len(ts) == 13  # milliseconds
    key.public_key().verify(
        base64.b64decode(headers[HEADER_SIGNATURE]), f"{ts}GET/trade-api/ws/v2".encode()
    )


def test_unsupported_key_type_is_rejected() -> None:
    from cryptography.hazmat.primitives.asymmetric import ec

    pem = ec.generate_private_key(ec.SECP256R1()).private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    with pytest.raises(TypeError, match="Ed25519 or RSA"):
        Signer.from_pem("k", pem)


def test_missing_key_file_has_helpful_error(tmp_path: object) -> None:
    from pathlib import Path

    with pytest.raises(FileNotFoundError, match="kalshi-demo-key"):
        Signer.from_file("k", Path(str(tmp_path)) / "missing.pem")


def test_repr_never_contains_key_material() -> None:
    signer = Signer("key-id", _rfc_key())
    assert repr(signer) == "Signer(key_id='key-id', key_type='ed25519')"
