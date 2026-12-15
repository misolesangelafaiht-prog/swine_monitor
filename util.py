"""Small request helpers shared by the web app (client address, proxy detection, public base URL)."""
from flask import request, has_request_context

import config

# Headers a tunnel / reverse proxy adds. A request carrying any of them did NOT come straight from this Pi.
PROXY_HEADERS = ("CF-Connecting-IP", "CF-Ray", "CF-Visitor", "X-Forwarded-For", "X-Forwarded-Host",
                 "X-Forwarded-Proto", "X-Real-IP", "Forwarded")


def is_local_direct_request():
    """True only for a request made by a program on this Pi itself (main.py), not via a tunnel."""
    if request.remote_addr not in ("127.0.0.1", "::1"):
        return False
    if any(h in request.headers for h in PROXY_HEADERS):
        return False
    host = request.host
    host = host[1:host.index("]")] if host.startswith("[") else host.rsplit(":", 1)[0]
    return host in ("127.0.0.1", "localhost", "::1")


def client_ip():
    """Visitor address; behind the tunnel every request comes from 127.0.0.1, so use Cloudflare's header."""
    if not has_request_context():
        return ""
    if request.remote_addr in ("127.0.0.1", "::1"):
        fwd = request.headers.get("CF-Connecting-IP") or request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
        if fwd:
            return fwd
    return request.remote_addr or "unknown"


def is_https_request():
    return (request.is_secure
            or request.headers.get("X-Forwarded-Proto", "").lower() == "https"
            or '"https"' in request.headers.get("CF-Visitor", ""))


def base_url():
    """Address used in e-mailed links: APP_BASE_URL if set, otherwise the address the visitor used."""
    if config.APP_BASE_URL:
        return config.APP_BASE_URL
    if not has_request_context():
        return "http://localhost:5000"
    scheme = "https" if is_https_request() else "http"
    host = request.headers.get("X-Forwarded-Host") or request.host
    return scheme + "://" + host
