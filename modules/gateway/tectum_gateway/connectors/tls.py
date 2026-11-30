"""TLS for targets that carry a credential.

A credential goes only over a connection whose other end has been verified. There are
three ways to verify it, chosen per entry in tectum.yaml:

* the system's trust store (the default for an ``https`` URL);
* ``ca_file``: a PEM file of certificate authorities to trust instead; the host name
  is still checked;
* ``tls_fingerprint``: trust exactly one certificate, named by its SHA-256 fingerprint,
  like an SSH host key. For a device whose certificate does not name the address you
  reach it by, or is self-signed, or has lapsed. Host name and dates are not checked:
  the connection is trusted because the other end holds that certificate's key.

How pinning works: before the first request, the certificate the server presents is
read (no credential is sent on that connection) and compared with the pin. Only if it
matches is it loaded as the sole trust anchor of the client that then carries the
credential, so every later connection is verified during the handshake against that
certificate. A server that later presents another certificate fails the handshake
before a byte of the request is sent.

``allow_insecure: true`` is the only way to send a credential over plain ``http`` or
with verification off, and it has to be written in the entry.
"""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import re
import ssl
from datetime import datetime, timezone
from urllib.parse import urlsplit

# OpenSSL's X509_V_FLAG_NO_CHECK_TIME; Python has no name for it. Used only for a pinned
# certificate, whose identity does not depend on its dates.
_NO_CHECK_TIME = 0x200000
_HEX = re.compile(r"^[0-9a-f]{64}$")


def normalise_fingerprint(value: object) -> str:
    """'sha256:AB:CD:...' / 'AB:CD:...' / 'abcd...' -> 64 lower-case hex digits. Raises ValueError."""
    if not isinstance(value, str):
        raise ValueError("tls_fingerprint must be a string")
    text = value.strip().lower()
    if text.startswith("sha256:"):
        text = text[len("sha256:"):]
    elif ":" in text and len(text.split(":", 1)[0]) > 2:   # some other algorithm named
        raise ValueError("tls_fingerprint must be a SHA-256 fingerprint (sha256:...)")
    text = text.replace(":", "").replace(" ", "")
    if not _HEX.match(text):
        raise ValueError("tls_fingerprint must be 32 bytes of hex, as `openssl x509 -fingerprint "
                         "-sha256` prints it")
    return text


def fingerprint_of(der: bytes) -> str:
    digest = hashlib.sha256(der).hexdigest().upper()
    return "sha256:" + ":".join(digest[i:i + 2] for i in range(0, 64, 2))


def not_after(der: bytes) -> datetime | None:
    try:
        from cryptography import x509
    except ImportError:  # pragma: no cover - cryptography comes with asyncssh
        return None
    try:
        return x509.load_der_x509_certificate(der).not_valid_after_utc
    except ValueError:
        return None


def pinned_context(der: bytes) -> ssl.SSLContext:
    """A client context that trusts this one certificate and nothing else."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.check_hostname = False                 # identity comes from the pin, not the name
    ctx.verify_mode = ssl.CERT_REQUIRED
    # Plain ints: ssl.VerifyFlags drops bits it has no name for when complemented, and
    # _NO_CHECK_TIME is one of those.
    flags = (int(ctx.verify_flags) | int(ssl.VERIFY_X509_PARTIAL_CHAIN) | _NO_CHECK_TIME) \
        & ~int(ssl.VERIFY_X509_STRICT)
    ctx.verify_flags = flags
    if int(ctx.verify_flags) & _NO_CHECK_TIME == 0:      # pragma: no cover - would be a Python change
        raise RuntimeError("this Python cannot pin a certificate without checking its dates")
    ctx.load_verify_locations(cadata=ssl.DER_cert_to_PEM_cert(der))
    return ctx


def ca_context(ca_file: str) -> ssl.SSLContext:
    """Verify against this PEM bundle instead of the system's, host name included."""
    ctx = ssl.create_default_context(cafile=ca_file)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


def host_port(url: str) -> tuple[str, int]:
    parts = urlsplit(url)
    if not parts.hostname:
        raise ValueError("url has no host")
    return parts.hostname, parts.port or (443 if parts.scheme == "https" else 80)


async def peer_certificate(host: str, port: int, timeout_s: float) -> bytes:
    """The certificate the server presents, unverified. Nothing is sent but the handshake."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    try:
        ipaddress.ip_address(host)
        sni = None                              # no SNI for an address
    except ValueError:
        sni = host
    reader, writer = await asyncio.wait_for(
        asyncio.open_connection(host, port, ssl=ctx, server_hostname=sni or ""), timeout_s)
    try:
        sslobj = writer.get_extra_info("ssl_object")
        der = sslobj.getpeercert(binary_form=True) if sslobj is not None else None
    finally:
        writer.close()
        try:
            await asyncio.wait_for(writer.wait_closed(), 2)
        except (OSError, TimeoutError, ssl.SSLError):
            pass
    if not der:
        raise ssl.SSLError("the server presented no certificate")
    return der


def expired(der: bytes) -> str | None:
    """'2026-07-31' when the certificate's end date has passed, else None."""
    end = not_after(der)
    if end is not None and end < datetime.now(timezone.utc):
        return f"{end:%Y-%m-%d}"
    return None


def main(argv: list[str]) -> int:
    """`python -m tectum_gateway fingerprint https://host:port`: print the fingerprint to pin."""
    if len(argv) != 2 or not argv[1].startswith("https://"):
        print("usage: python -m tectum_gateway fingerprint https://host[:port]")
        return 2
    host, port = host_port(argv[1])
    der = asyncio.run(peer_certificate(host, port, 10))
    print(f"tls_fingerprint: {fingerprint_of(der)}")
    end = not_after(der)
    if end is not None:
        print(f"# valid until {end:%Y-%m-%d}{' (expired)' if expired(der) else ''}; "
              "check this matches what the device's own admin page shows before you pin it")
    return 0

