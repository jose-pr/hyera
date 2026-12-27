"""Build the case inputs that are committed as text and generated when used.

``data/*.eyaml.in`` becomes ``*.eyaml`` under a fresh RSA key, written to the
case's ``keys/``: each ``<<"text">>`` marker is replaced by the base64 PKCS7
envelope of that JSON string, and ``<<wrapped "text">>`` folds it over several
lines. ``data/*.utf16le`` (BOM added) and ``data/*.latin1`` are re-encoded
under the name without that suffix. ``cryptography`` is imported only when
something is encrypted.
"""

import atexit
import base64
import codecs
import functools
import json
import os
import re
import shutil
import tempfile
from pathlib import Path

PRIVATE_KEY_FILE = "keys/private_key.pkcs7.pem"

_MARKER = re.compile(r'<<(wrapped )?(".*?")>>')
_ENCODINGS = {
    ".latin1": (b"", "latin-1"),
    ".utf16le": (codecs.BOM_UTF16_LE, "utf-16-le"),
}

_AES_OIDS = {
    128: "2.16.840.1.101.3.4.1.2",
    192: "2.16.840.1.101.3.4.1.22",
    256: "2.16.840.1.101.3.4.1.42",
}


def _der_len(n: int) -> bytes:
    if n < 0x80:
        return bytes([n])
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(raw)]) + raw


def _tlv(tag: int, content: bytes) -> bytes:
    return bytes([tag]) + _der_len(len(content)) + content


def _oid_bytes(dotted: str) -> bytes:
    parts = [int(x) for x in dotted.split(".")]
    out = bytes([parts[0] * 40 + parts[1]])
    for p in parts[2:]:
        if p == 0:
            out += bytes([0])
            continue
        chunk = []
        while p:
            chunk.insert(0, p & 0x7F)
            p >>= 7
        for i in range(len(chunk) - 1):
            chunk[i] |= 0x80
        out += bytes(chunk)
    return out


def _oid(dotted: str) -> bytes:
    return _tlv(0x06, _oid_bytes(dotted))


def _envelope(
    plaintext: bytes,
    pubkey,
    *,
    bits: int = 256,
    constructed: bool = False,
    indefinite: bool = False,
    key_oid: str = "1.2.840.113549.1.1.1",
    content_oid=None,
    iv_len: int = 16,
    originator: bool = False,
) -> bytes:
    """Hand-build a minimal PKCS7 ``EnvelopedData`` ``ContentInfo`` blob
    encrypted to ``pubkey`` -- the encoder side of :func:`hyera.backends._eyaml.
    _pkcs7_decrypt`'s decoder, used only by the tests."""
    from cryptography.hazmat.primitives import padding as sympad
    from cryptography.hazmat.primitives.asymmetric import padding
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    if content_oid is None:
        content_oid = _AES_OIDS[bits]
    key = os.urandom(bits // 8)
    iv = os.urandom(iv_len)
    padder = sympad.PKCS7(128).padder()
    padded = padder.update(plaintext) + padder.finalize()
    encryptor = Cipher(
        algorithms.AES(key), modes.CBC(iv[:16].ljust(16, b"\0"))
    ).encryptor()
    ciphertext = encryptor.update(padded) + encryptor.finalize()
    enc_key = pubkey.encrypt(key, padding.PKCS1v15())

    rid = _tlv(0x30, _tlv(0x30, b"") + _tlv(0x02, b"\x01"))
    key_alg = _tlv(0x30, _oid(key_oid) + _tlv(0x05, b""))
    ktri = _tlv(0x30, _tlv(0x02, b"\x00") + rid + key_alg + _tlv(0x04, enc_key))
    rinfos = _tlv(0x31, ktri)

    content_alg = _tlv(0x30, _oid(content_oid) + _tlv(0x04, iv))
    content_type = _oid("1.2.840.113549.1.7.1")
    if constructed:
        half = len(ciphertext) // 2
        chunks = _tlv(0x04, ciphertext[:half]) + _tlv(0x04, ciphertext[half:])
        enc_content = bytes([0xA0]) + _der_len(len(chunks)) + chunks
    else:
        enc_content = bytes([0x80]) + _der_len(len(ciphertext)) + ciphertext
    eci = _tlv(0x30, content_type + content_alg + enc_content)

    originator_info = _tlv(0xA0, b"") if originator else b""
    env_body = _tlv(0x02, b"\x00") + originator_info + rinfos + eci
    if indefinite:
        env = bytes([0x30, 0x80]) + env_body + b"\x00\x00"
    else:
        env = _tlv(0x30, env_body)

    explicit = bytes([0xA0]) + _der_len(len(env)) + env
    return _tlv(0x30, _oid("1.2.840.113549.1.7.3") + explicit)


def _token(der: bytes) -> str:
    return "ENC[PKCS7,{}]".format(base64.b64encode(der).decode("ascii"))


@functools.lru_cache(maxsize=None)
def _workspace() -> Path:
    path = tempfile.mkdtemp(prefix="hyera-fixtures-")
    atexit.register(shutil.rmtree, path, ignore_errors=True)
    return Path(path)


@functools.lru_cache(maxsize=None)
def materialize_case(case_dir: Path) -> Path:
    """``case_dir`` itself, or a generated ``.../cases/<name>`` copy to run from.

    The copy keeps that tail because recorded messages are normalized by it.
    """
    data = case_dir / "data"
    templates = sorted(data.glob("*.eyaml.in"))
    encoded = sorted(p for p in data.glob("*") if p.suffix in _ENCODINGS)
    if not templates and not encoded:
        return case_dir

    target = _workspace() / "cases" / case_dir.name
    shutil.copytree(case_dir, target)
    for source in encoded:
        copy = target / source.relative_to(case_dir)
        bom, encoding = _ENCODINGS[copy.suffix]
        text = copy.read_bytes().decode("utf-8")
        copy.with_suffix("").write_bytes(bom + text.encode(encoding))
        copy.unlink()
    if templates:
        public_key = _write_private_key(target / PRIVATE_KEY_FILE)
        for source in templates:
            _encrypt_template(target / source.relative_to(case_dir), public_key)
    return target


def _write_private_key(path: Path):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    return key.public_key()


def _encrypt_template(template: Path, public_key) -> None:
    text = template.read_bytes().decode("utf-8").replace("\r\n", "\n")

    def encrypt(match):
        der = _envelope(json.loads(match[2]).encode("utf-8"), public_key)
        encoded = base64.b64encode(der).decode("ascii")
        if not match[1]:
            return encoded
        line = text[text.rfind("\n", 0, match.start()) + 1 : match.start()]
        indent = line[: len(line) - len(line.lstrip())]
        chunks = (encoded[i : i + 60] for i in range(0, len(encoded), 60))
        return ("\n" + indent).join(chunks)

    template.with_suffix("").write_bytes(_MARKER.sub(encrypt, text).encode("utf-8"))
    template.unlink()
