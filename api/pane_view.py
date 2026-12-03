"""Multi-pane view: the ``/panes`` page and the narrow framing rule for its panes.

The multi-pane view (``static/panes.html`` + ``static/panes.js``) shows up to
``MAX_PANES`` copies of the app side by side, one same-origin ``<iframe>`` per
pane. Each iframe carries its profile in its ``name`` (``hermes-profile:<p>``,
the per-window pin of ``static/window_profile.js``), so every pane sends its own
profile with every request and panes never re-scope each other.

Every response denies framing (``X-Frame-Options: DENY``, CSP
``frame-ancestors 'none'``). The only exception is the app shell answering a
pane request, which gets ``SAMEORIGIN`` / ``'self'``: the browser then still
refuses any parent that is not this origin. A request is a pane request only
when ALL of these hold:

- the query has ``pane=1``;
- ``Sec-Fetch-Dest``, when the browser sends it, is ``iframe``;
- ``Sec-Fetch-Site``, when the browser sends it, is ``same-origin``.

Browsers only send ``Sec-Fetch-*`` to secure contexts (HTTPS, localhost), so a
plain-HTTP LAN address gets no such headers; ``frame-ancestors 'self'`` and
``SAMEORIGIN`` remain the enforcement there. The ``/panes`` page itself, the
login page, API responses and static files are never frameable.
"""

from __future__ import annotations

from urllib.parse import parse_qs

MAX_PANES = 4
PANE_QUERY_PARAM = "pane"


def _header(handler, name: str) -> str | None:
    headers = getattr(handler, "headers", None)
    if headers is None:
        return None
    try:
        value = headers.get(name)
    except Exception:
        return None
    if value is None:
        return None
    return str(value).strip().lower()


def is_pane_frame_request(handler, parsed) -> bool:
    """True when this app-shell request may be framed by a same-origin parent."""
    try:
        values = parse_qs(parsed.query or "", keep_blank_values=True).get(PANE_QUERY_PARAM)
    except Exception:
        return False
    if values != ["1"]:
        return False
    dest = _header(handler, "Sec-Fetch-Dest")
    if dest is not None and dest != "iframe":
        return False
    site = _header(handler, "Sec-Fetch-Site")
    if site is not None and site != "same-origin":
        return False
    return True


def mark_pane_frame_response(handler, parsed) -> bool:
    """Opt this response into same-origin framing when it is a pane request.

    ``api.helpers._security_headers`` consumes the flag for the next response
    only. Returns whether the flag was set.
    """
    if not is_pane_frame_request(handler, parsed):
        return False
    handler._frame_same_origin_preset = True
    return True


def serve_panes_page(handler) -> None:
    """Serve ``static/panes.html``. The page itself is never frameable."""
    from api import config as api_config
    from api.helpers import t
    from api.updates import WEBUI_VERSION
    from urllib.parse import quote

    path = api_config.get_static_root() / "panes.html"
    html = path.read_text(encoding="utf-8").replace("__WEBUI_VERSION__", quote(WEBUI_VERSION, safe=""))
    html = html.replace("__MAX_PANES__", str(MAX_PANES))
    return t(handler, html, content_type="text/html; charset=utf-8")
