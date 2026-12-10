"""Shared HTTP/TLS setup for the dataset read and the image fetches.

This exists because of a deployment failure that is invisible in development. A python.org
macOS build ships an empty OpenSSL trust store (`Install Certificates.command` is a manual
step), so every https request fails with CERTIFICATE_VERIFY_FAILED while curl on the same
machine works. Raspberry Pi OS has nothing at the OpenSSL default path either, but does have
/etc/ssl/certs/ca-certificates.crt.

A printer reporting "295 of 295 images failed" because of a trust store looks like a data
problem and wastes an afternoon. So: find a bundle wherever the platform keeps one, and if
there is none, say so once with the fix rather than emitting the same opaque error 2,000,000
times. Disabling verification was rejected - this writes bytes from the public internet onto a
device that may sit on a factory network.
"""

from __future__ import annotations

import os
import ssl
import sys
import urllib.request
from typing import IO

USER_AGENT = "FakePrinter/1.0 (print-layer-engine)"

# Checked in order; covers every plausible host for this program, including the CM4 target.
_CA_BUNDLE_CANDIDATES = (
    "/etc/ssl/cert.pem",  # macOS
    "/etc/ssl/certs/ca-certificates.crt",  # Debian, Ubuntu, Raspberry Pi OS
    "/etc/pki/tls/certs/ca-bundle.crt",  # RHEL, Fedora
    "/etc/ssl/ca-bundle.pem",  # SUSE
    "/opt/homebrew/etc/openssl@3/cert.pem",  # Homebrew, Apple silicon
    "/usr/local/etc/openssl@3/cert.pem",  # Homebrew, Intel
)

_warned = False


def build_ssl_context(ca_bundle: str | None = None, *, stderr: IO[str] | None = None) -> ssl.SSLContext:
    """Return a verifying SSL context with the best trust store this host can offer."""
    global _warned
    context = ssl.create_default_context()

    if ca_bundle:
        context.load_verify_locations(cafile=ca_bundle)
        return context

    if context.cert_store_stats()["x509_ca"] > 0:
        return context  # the interpreter's default store is populated; nothing to do

    for path in _candidate_paths():
        if path and os.path.isfile(path):
            try:
                context.load_verify_locations(cafile=path)
            except (ssl.SSLError, OSError):
                continue
            if context.cert_store_stats()["x509_ca"] > 0:
                return context

    if not _warned:
        _warned = True
        out = stderr if stderr is not None else sys.stderr
        out.write(
            "fakeprinter: no CA certificate bundle found; https requests will fail.\n"
            "             fix with one of:\n"
            "               - pass --ca-bundle /path/to/cert.pem\n"
            "               - set SSL_CERT_FILE=/path/to/cert.pem\n"
            "               - macOS python.org builds: run "
            '"/Applications/Python 3.x/Install Certificates.command"\n'
            "               - Debian/Raspberry Pi OS: sudo apt install ca-certificates\n"
            "             or run with --no-images to print without fetching assets.\n"
        )
    return context


def _candidate_paths() -> tuple[str | None, ...]:
    """Env var first, then certifi if installed, then platform locations.

    certifi is optional, not a dependency - the program works without it. It is checked only
    because if present it is almost certainly the bundle the host's other tools already trust.
    """
    certifi_path: str | None = None
    try:
        import certifi  # noqa: PLC0415 - optional, deliberately not a requirement

        certifi_path = certifi.where()
    except Exception:  # pragma: no cover - absence is the normal case
        certifi_path = None

    return (os.environ.get("SSL_CERT_FILE"), certifi_path, *_CA_BUNDLE_CANDIDATES)


def open_url(url: str, *, timeout: float, context: ssl.SSLContext | None):
    """urlopen with our User-Agent and trust store. Caller owns the response lifetime."""
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    return urllib.request.urlopen(request, timeout=timeout, context=context)  # noqa: S310
