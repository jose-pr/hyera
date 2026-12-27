"""Key fixtures and PKCS7 envelope builders shared by the eyaml test modules."""

from pathlib import Path

import pytest

pytest.importorskip("cryptography")

from cryptography.hazmat.primitives import serialization

from conformance._fixture_files import (  # noqa: F401  (re-exported)
    PRIVATE_KEY_FILE,
    _AES_OIDS,
    _der_len,
    _envelope,
    _oid,
    _tlv,
    _token,
    materialize_case,
)
from hyera.backends._eyaml import _load_private_key, decrypt_string

FIXTURE = materialize_case(
    Path(__file__).resolve().parent / "conformance" / "cases" / "backend-eyaml-pkcs7"
)


PRIVATE_KEY_PATH = str(FIXTURE / PRIVATE_KEY_FILE)


@pytest.fixture(scope="module")
def public_key():
    with open(PRIVATE_KEY_PATH, "rb") as fh:
        private_key = serialization.load_pem_private_key(fh.read(), password=None)
    return private_key.public_key()


@pytest.fixture(scope="module")
def private_key():
    # `_pkcs7_decrypt` takes an already-loaded key object (`decrypt_string`
    # parses it once per call and reuses it across every token), not raw
    # PEM bytes -- the tests that exercise it directly need the same shape.
    with open(PRIVATE_KEY_PATH, "rb") as fh:
        return _load_private_key(fh.read())


def _decrypt(token: str, options=None):
    opts = {"pkcs7_private_key": PRIVATE_KEY_PATH}
    if options:
        opts.update(options)
    return decrypt_string(token, opts, "k", "secrets.eyaml")
