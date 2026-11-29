#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Request-origin checks for the dashboard.

Pure (stdlib only, no Flask) so the rules can be unit-tested offline; the Flask
hooks in :mod:`app.web.server` only feed these the request's headers.

The dashboard's default is loopback with no password, which is fine against the
network but NOT against the operator's own browser: any web page can make that
browser send a request to ``http://127.0.0.1:<port>``. Two attacks, two checks:

* **Cross-site request forgery** -- a page POSTs to ``/cookie``, ``/uploadConfig``,
  ``/shutdown`` ... The routes read the raw body whatever the Content-Type, so a
  "simple" cross-origin ``text/plain`` POST needed no CORS preflight.
  :func:`origin_allowed` refuses state-changing requests whose ``Origin`` is not
  the dashboard itself.
* **DNS rebinding** -- a page on ``evil.example`` re-points that name at
  127.0.0.1 and then reads ``/backup`` (which contains cookie.txt) as a
  same-origin request. The browser still sends ``Host: evil.example``, so
  :func:`host_allowed` refuses any Host that is a foreign DNS name.
"""

import ipaddress
from urllib.parse import urlsplit

SAFE_METHODS = ('GET', 'HEAD', 'OPTIONS')


def split_host(value):
    """``'127.0.0.1:5000'`` / ``'[::1]:5000'`` / ``'LocalHost'`` -> lower-case host, no port."""
    value = (value or '').strip().lower()
    if value.startswith('['):
        end = value.find(']')
        return value[1:end] if end != -1 else value
    if value.count(':') == 1:
        return value.rsplit(':', 1)[0]
    return value


def host_allowed(host_header, machine_name=''):
    """True when the Host header names this machine rather than a foreign DNS name.

    Accepted: any IP literal (rebinding needs a DNS name, so an IP is never the
    attacker's), ``localhost``, and this machine's own hostname (plus its mDNS
    ``.local`` form) for LAN use. The port is deliberately ignored: a rebinding
    page uses the real port anyway, and checking it only breaks port forwards.
    """
    host = split_host(host_header)
    if not host:
        return False
    if host == 'localhost':
        return True
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    name = (machine_name or '').strip().lower()
    return bool(name) and host in (name, name + '.local')


def origin_allowed(method, origin, sec_fetch_site, host_header):
    """True unless this is a state-changing request sent by some OTHER site.

    Read-only methods always pass (they change nothing; reading the reply
    cross-origin is already blocked by the browser, and rebinding is
    :func:`host_allowed`'s job). A request with no ``Origin`` at all is a
    non-browser client -- the desktop shell's own urllib POST, curl -- and passes.
    ``Origin: null`` (sandboxed iframe, ``file://``) is a mismatch, not an absence.
    """
    if (method or '').upper() in SAFE_METHODS:
        return True
    if (sec_fetch_site or '').strip().lower() == 'cross-site':
        return False
    if origin is None or origin.strip() == '':
        return True
    origin = origin.strip().lower()
    if origin == 'null':
        return False
    return urlsplit(origin).netloc == (host_header or '').strip().lower()


def cross_site_read_allowed(sec_fetch_site, sec_fetch_mode, sec_fetch_dest):
    """Fetch Metadata resource-isolation check for READ requests (GET/HEAD).

    :func:`origin_allowed` lets every read through, because a read changes
    nothing and the browser already hides a cross-origin reply. This adds
    defence in depth: another site may still *link* to the dashboard (a
    top-level navigation), but may not embed or fetch it -- ``<img>``,
    ``<script>``, ``fetch()``, an ``<iframe>`` -- which keeps e.g. ``/backup``
    (it carries cookie.txt) out of any cross-site subresource request.

    Missing headers (non-browser clients, older browsers) pass.
    """
    site = (sec_fetch_site or '').strip().lower()
    if site != 'cross-site':
        return True
    mode = (sec_fetch_mode or '').strip().lower()
    dest = (sec_fetch_dest or '').strip().lower()
    return mode == 'navigate' and dest in ('document', '')
