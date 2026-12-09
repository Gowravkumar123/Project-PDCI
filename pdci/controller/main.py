"""Controller entrypoint:  python -m pdci.controller.main"""

from __future__ import annotations

import ipaddress
import logging
import sys

import uvicorn

from ..config import ControllerSettings
from .app import create_app
from .security import DEFAULT_DEV_TOKEN

log = logging.getLogger("pdci.controller")


def _is_loopback(host: str) -> bool:
    if host in ("localhost", ""):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def enforce_security(settings: ControllerSettings) -> None:
    """Fail closed before opening a socket if the configuration is unsafe."""
    loopback = _is_loopback(settings.host)
    using_default_token = settings.auth_token == DEFAULT_DEV_TOKEN
    have_tls = bool(settings.tls_certfile and settings.tls_keyfile)

    if not loopback and using_default_token:
        log.error(
            "Refusing to start: bound to %s (not loopback) with the built-in dev "
            "token. Set a strong PDCI_AUTH_TOKEN before exposing PDCI on a network.",
            settings.host,
        )
        sys.exit(2)

    if using_default_token:
        log.warning(
            "Using the built-in DEV auth token. Fine for a single-machine trial; "
            "set PDCI_AUTH_TOKEN for anything shared."
        )
    if not loopback and not have_tls:
        log.warning(
            "Serving plaintext HTTP on %s. On a LAN, set PDCI_TLS_CERTFILE/"
            "PDCI_TLS_KEYFILE and firewall the port; never expose it to the internet.",
            settings.host,
        )


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    settings = ControllerSettings()
    enforce_security(settings)

    app = create_app(settings)

    ssl_kwargs = {}
    if settings.tls_certfile and settings.tls_keyfile:
        ssl_kwargs = {
            "ssl_certfile": settings.tls_certfile,
            "ssl_keyfile": settings.tls_keyfile,
        }
        log.info("TLS enabled")
        if settings.tls_ca_certfile:
            import ssl as _ssl

            ssl_kwargs["ssl_ca_certs"] = settings.tls_ca_certfile
            ssl_kwargs["ssl_cert_reqs"] = (
                _ssl.CERT_REQUIRED if settings.tls_require_client_cert else _ssl.CERT_OPTIONAL
            )
            if settings.tls_require_client_cert:
                log.info("Mutual TLS enabled: workers must present a client cert signed by the CA")
    elif settings.tls_ca_certfile or settings.tls_require_client_cert:
        log.warning(
            "Ignoring mTLS settings: set PDCI_TLS_CERTFILE and PDCI_TLS_KEYFILE to serve HTTPS first."
        )

    uvicorn.run(app, host=settings.host, port=settings.port, log_level="info", **ssl_kwargs)


if __name__ == "__main__":
    main()
