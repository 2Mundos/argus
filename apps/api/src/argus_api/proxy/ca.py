"""Per-install name-constrained root CA and leaf certificates (credential-proxy
spec 3.2).

The CA key never leaves `<ca_dir>/ca.key` (mode 0600); `ca.pem` is the public
certificate task containers trust. Its `nameConstraints` permit only the credential
hosts, so a leaked key cannot vouch for any other site. The host set is fixed when
the CA is issued: `ProxyCA.ensure` compares it with the certificate on disk at each
start and reissues on a difference.

Leaf certificates (`LeafIssuer`) are short-lived and cached per hostname. Their
lifetime and the cache are provisional until task 2d records the final answer to
the spec's open question.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import secrets
import ssl
import tempfile
import threading
from collections import OrderedDict
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Protocol

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from argus_api.db import Database
from argus_api.proxy import scopes

log = logging.getLogger(__name__)

CA_KEY_FILE = "ca.key"
CA_CERT_FILE = "ca.pem"
CA_VALID_DAYS = 3650
LEAF_VALID = timedelta(hours=24)  # provisional (spec 4)
LEAF_RENEW_BEFORE = timedelta(hours=1)
LEAF_CACHE_SIZE = 256  # provisional (spec 4)
CLOCK_SKEW = timedelta(minutes=5)

# The credential hosts of spec 3.3 that do not depend on configuration.
STATIC_CREDENTIAL_HOSTS = frozenset(
    {
        scopes.ANTHROPIC_HOST,
        scopes.OPENAI_API_HOST,
        scopes.CHATGPT_HOST,
        scopes.CURSOR_HOST,
        scopes.GEMINI_HOST,
        scopes.GOOGLE_USERINFO_HOST,
        *scopes.CLOUDCODE_HOSTS,
        scopes.MUSE_HOST,
        scopes.GITHUB_GIT_HOST,
        scopes.GITHUB_API_HOST,
    }
)


def bare_host(authority: str) -> str:
    """The host of a canonical `host[:port]` authority (no port, no brackets)."""
    if authority.startswith("["):
        return authority[1 : authority.index("]")]
    return authority.partition(":")[0]


def _general_name(host: str) -> x509.GeneralName:
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return x509.DNSName(host)
    return x509.IPAddress(ipaddress.ip_network(ip))


def _san(host: str) -> x509.GeneralName:
    try:
        return x509.IPAddress(ipaddress.ip_address(host))
    except ValueError:
        return x509.DNSName(host)


async def forge_hosts(db: Database) -> frozenset[str]:
    """Hosts of the active forge integrations (the repository accounts that can
    hold a credential for the proxy to inject)."""
    hosts: set[str] = set()
    async with (
        db.read() as conn,
        conn.execute(
            "SELECT config FROM integrations WHERE kind = 'forge' AND state = 'active'"
        ) as cur,
    ):
        async for row in cur:
            try:
                host = json.loads(row["config"]).get("host")
            except (TypeError, ValueError):
                continue
            if isinstance(host, str) and host.strip():
                candidate = host.strip().lower().rstrip(".")
                try:
                    _general_name(candidate)
                except ValueError:
                    log.warning("ignoring malformed forge host %r in proxy CA", host)
                    continue
                hosts.add(candidate)
    return frozenset(hosts)


def _write_atomic(path: Path, data: bytes, mode: int, *, sync: bool = True) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            if sync:
                os.fsync(f.fileno())
        tmp.replace(path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _write_private(path: Path, data: bytes, *, sync: bool = True) -> None:
    _write_atomic(path, data, 0o600, sync=sync)


class ProxyCA:
    """The install's root CA, kept in `ca_dir` next to `token.key`."""

    def __init__(
        self, ca_dir: Path, *, now: Callable[[], datetime] = lambda: datetime.now(UTC)
    ) -> None:
        self.dir = ca_dir
        self._now = now
        self._cert: x509.Certificate | None = None
        self._key: ec.EllipticCurvePrivateKey | None = None
        self._dns_names: frozenset[str] = frozenset()
        self._ip_addrs: frozenset[str] = frozenset()

    @property
    def cert_path(self) -> Path:
        """The public certificate, safe to mount read-only into containers."""
        return self.dir / CA_CERT_FILE

    @property
    def cert_pem(self) -> bytes:
        return self.cert_path.read_bytes()

    @property
    def certificate(self) -> x509.Certificate:
        assert self._cert is not None, "ProxyCA.ensure was not called"
        return self._cert

    def permitted_hosts(self) -> frozenset[str]:
        """The names the loaded CA may sign for."""
        return self._dns_names | self._ip_addrs

    def covers(self, authority: str) -> bool:
        """Is this canonical authority's host a name the CA may sign for?"""
        host = bare_host(authority)
        try:
            ip = str(ipaddress.ip_address(host))
        except ValueError:
            return any(
                host == name or host.endswith("." + name) for name in self._dns_names
            )
        return ip in self._ip_addrs

    def _set_loaded(
        self, cert: x509.Certificate, key: ec.EllipticCurvePrivateKey
    ) -> None:
        self._cert, self._key = cert, key
        self._dns_names, self._ip_addrs = _split_constraints(cert)

    def ensure(self, extra_hosts: Iterable[str] = ()) -> bool:
        """Load the CA, creating or reissuing it when the desired host set differs
        from the constraints on disk. Returns True when a new CA was issued."""
        desired = frozenset(STATIC_CREDENTIAL_HOSTS | {h.lower() for h in extra_hosts})
        self.dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.dir.chmod(0o700)
        existing = self._load()
        if existing is not None and _constraints(existing[0]) == desired:
            self._set_loaded(*existing)
            return False
        self._issue(desired)
        if existing is None:
            log.info("credential proxy CA created for %d hosts", len(desired))
        else:
            old = _constraints(existing[0])
            log.warning(
                "credential proxy CA reissued: host set changed (added %s, removed %s)",
                sorted(desired - old),
                sorted(old - desired),
            )
        return True

    def _load(self) -> tuple[x509.Certificate, ec.EllipticCurvePrivateKey] | None:
        key_path, cert_path = self.dir / CA_KEY_FILE, self.cert_path
        if not key_path.exists() or not cert_path.exists():
            return None
        try:
            if (key_path.stat().st_mode & 0o777) != 0o600:
                key_path.chmod(0o600)
        except OSError:
            pass
        try:
            cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
            key = serialization.load_pem_private_key(key_path.read_bytes(), None)
            _constraints(cert)
        except (ValueError, TypeError, x509.ExtensionNotFound):
            return None
        if not isinstance(key, ec.EllipticCurvePrivateKey):
            return None
        if cert.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
        ) != key.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
        ):
            return None
        if cert.not_valid_after_utc <= self._now() + timedelta(days=30):
            return None
        return cert, key

    def _issue(self, hosts: frozenset[str]) -> None:
        key = ec.generate_private_key(ec.SECP256R1())
        now = self._now()
        name = x509.Name(
            [x509.NameAttribute(NameOID.COMMON_NAME, "Argus credential proxy CA")]
        )
        cert = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - CLOCK_SKEW)
            .not_valid_after(now + timedelta(days=CA_VALID_DAYS))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .add_extension(
                x509.KeyUsage(
                    digital_signature=False,
                    content_commitment=False,
                    key_encipherment=False,
                    data_encipherment=False,
                    key_agreement=False,
                    key_cert_sign=True,
                    crl_sign=False,
                    encipher_only=False,
                    decipher_only=False,
                ),
                critical=True,
            )
            .add_extension(
                x509.NameConstraints(
                    permitted_subtrees=[_general_name(h) for h in sorted(hosts)],
                    excluded_subtrees=None,
                ),
                critical=True,
            )
            .add_extension(
                x509.SubjectKeyIdentifier.from_public_key(key.public_key()),
                critical=False,
            )
            .sign(key, hashes.SHA256())
        )
        _write_private(
            self.dir / CA_KEY_FILE,
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            ),
        )
        _write_atomic(
            self.cert_path, cert.public_bytes(serialization.Encoding.PEM), 0o644
        )
        self._set_loaded(cert, key)

    def sign_leaf(self, host: str, now: datetime) -> tuple[bytes, bytes, datetime]:
        """`(cert_pem, key_pem, not_after)` of a fresh leaf for `host`."""
        assert self._key is not None and self._cert is not None
        key = ec.generate_private_key(ec.SECP256R1())
        not_after = now + LEAF_VALID
        cert = (
            x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host)]))
            .issuer_name(self._cert.subject)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - CLOCK_SKEW)
            .not_valid_after(not_after)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), True)
            .add_extension(
                x509.KeyUsage(
                    digital_signature=True,
                    content_commitment=False,
                    key_encipherment=False,
                    data_encipherment=False,
                    key_agreement=False,
                    key_cert_sign=False,
                    crl_sign=False,
                    encipher_only=False,
                    decipher_only=False,
                ),
                critical=True,
            )
            .add_extension(x509.SubjectAlternativeName([_san(host)]), False)
            .add_extension(
                x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), False
            )
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(
                    self._key.public_key()
                ),
                False,
            )
            .sign(self._key, hashes.SHA256())
        )
        return (
            cert.public_bytes(serialization.Encoding.PEM),
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            ),
            not_after,
        )


def _split_constraints(cert: x509.Certificate) -> tuple[frozenset[str], frozenset[str]]:
    value = cert.extensions.get_extension_for_class(x509.NameConstraints).value
    dns_names: set[str] = set()
    ip_addrs: set[str] = set()
    for subtree in value.permitted_subtrees or []:
        if isinstance(subtree, x509.DNSName):
            dns_names.add(subtree.value)
        elif isinstance(subtree, x509.IPAddress):
            net = subtree.value
            if isinstance(net, ipaddress.IPv4Network | ipaddress.IPv6Network):
                ip_addrs.add(str(net.network_address))
    return frozenset(dns_names), frozenset(ip_addrs)


def _constraints(cert: x509.Certificate) -> frozenset[str]:
    dns_names, ip_addrs = _split_constraints(cert)
    return dns_names | ip_addrs


class LeafIssuer(Protocol):
    """Server-side TLS contexts for the hosts the CONNECT handler terminates."""

    def server_context(self, host: str) -> ssl.SSLContext: ...


class CryptographyLeafIssuer:
    """Leaves from `cryptography`, cached per hostname (LRU, 24 h leaves renewed
    an hour before they lapse). Parameters are provisional (spec 4)."""

    def __init__(
        self,
        ca: ProxyCA,
        *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._ca = ca
        self._now = now
        self._cache: OrderedDict[str, tuple[datetime, ssl.SSLContext]] = OrderedDict()
        self._lock = threading.Lock()

    def server_context(self, host: str) -> ssl.SSLContext:
        with self._lock:
            now = self._now()
            hit = self._cache.get(host)
            if hit is not None and hit[0] - LEAF_RENEW_BEFORE > now:
                self._cache.move_to_end(host)
                return hit[1]
            cert_pem, key_pem, not_after = self._ca.sign_leaf(host, now)
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            ctx.set_alpn_protocols(["http/1.1"])  # never h2: the handler speaks 1.1
            # `load_cert_chain` takes paths only; the key file lives for this call.
            with tempfile.TemporaryDirectory(prefix="argus-leaf-") as tmp:
                cert_file, key_file = Path(tmp, "leaf.pem"), Path(tmp, "leaf.key")
                cert_file.write_bytes(cert_pem)
                _write_private(key_file, key_pem, sync=False)
                ctx.load_cert_chain(cert_file, key_file)
            self._cache[host] = (not_after, ctx)
            while len(self._cache) > LEAF_CACHE_SIZE:
                self._cache.popitem(last=False)
            return ctx
