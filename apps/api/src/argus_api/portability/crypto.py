"""`secrets.enc`: a JSON envelope, AES-256-GCM under a scrypt-derived key.

The passphrase is the only key material; it is never stored or logged. The
envelope's header (version, KDF parameters, salt, nonce) is the GCM associated
data, so a changed parameter fails authentication.
"""

import base64
import json
import os
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from argus_api.errors import DomainError, ValidationFailedError

MIN_PASSPHRASE = 12
_N, _R, _P = 32768, 8, 1
_MAX_N = 2**20  # an envelope may not ask the importer for unbounded work


class BadPassphraseError(DomainError):
    status = 422
    code = "export_bad_passphrase"


def check_passphrase(passphrase: str | None) -> str:
    if passphrase is None or len(passphrase) < MIN_PASSPHRASE:
        raise ValidationFailedError(
            f"the passphrase needs at least {MIN_PASSPHRASE} characters",
            code="passphrase_too_short",
        )
    return passphrase


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _key(passphrase: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    return Scrypt(salt=salt, length=32, n=n, r=r, p=p).derive(passphrase.encode())


def _aad(header: dict[str, Any]) -> bytes:
    return json.dumps(header, sort_keys=True, separators=(",", ":")).encode()


def seal(passphrase: str, payload: dict[str, Any]) -> bytes:
    salt, nonce = os.urandom(16), os.urandom(12)
    header: dict[str, Any] = {
        "v": 1,
        "kdf": "scrypt",
        "n": _N,
        "r": _R,
        "p": _P,
        "salt": _b64(salt),
        "nonce": _b64(nonce),
    }
    plain = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ct = AESGCM(_key(passphrase, salt, _N, _R, _P)).encrypt(nonce, plain, _aad(header))
    return json.dumps({**header, "ct": _b64(ct)}).encode()


def open_envelope(passphrase: str, blob: bytes) -> dict[str, Any]:
    try:
        env = json.loads(blob)
        header = {k: env[k] for k in ("v", "kdf", "n", "r", "p", "salt", "nonce")}
        ct = base64.b64decode(env["ct"], validate=True)
        salt = base64.b64decode(header["salt"], validate=True)
        nonce = base64.b64decode(header["nonce"], validate=True)
        n, r, p = int(header["n"]), int(header["r"]), int(header["p"])
        if header["v"] != 1 or header["kdf"] != "scrypt" or not 2 <= n <= _MAX_N:
            raise ValueError("unsupported envelope")
        if len(nonce) != 12 or r > 32 or p > 16:
            raise ValueError("unsupported envelope")
    except (ValueError, KeyError, TypeError) as exc:
        raise ValidationFailedError(
            "secrets.enc is not a valid envelope", code="export_corrupt"
        ) from exc
    try:
        plain = AESGCM(_key(passphrase, salt, n, r, p)).decrypt(nonce, ct, _aad(header))
    except InvalidTag as exc:
        raise BadPassphraseError("the passphrase does not open secrets.enc") from exc
    return json.loads(plain)
