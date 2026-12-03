# Multi-pane view (`/panes`)

The multi-pane view shows up to **4** copies of the app side by side, one per
pane, so several profiles can be watched and driven at once. It is desktop only.

Files:
- `api/pane_view.py`: the `/panes` route and the framing rule.
- `api/helpers.py` (`_security_headers`) and `server.py` (`end_headers`): the
  per-response framing headers.
- `static/panes.html`, `static/panes.js`, `static/panes.css`: the pane page.
- `static/pane_mode.js`: pane mode inside the embedded app.

## Panes

A **chat pane** is the full app in a same-origin `<iframe>`:

- The iframe's `name` is `hermes-profile:<profile>`, set before the frame
  navigates. That is the per-window profile pin of `static/window_profile.js`,
  so every request the pane makes carries its own profile:
  - fetch sends `X-Hermes-Profile`;
  - EventSource and media URLs carry `window_profile`.

  Panes therefore never re-scope each other or the single view, and no pane can
  trigger `409 session_profile_mismatch` in another. Switching profile inside a
  pane re-pins that pane only; the pane page reads the new pin back.
- The iframe URL is `./?pane=1`, or `session/<id>?pane=1` once the pane has a
  session.

A **delegates pane** is a read-only view of the delegates of the chat open in
another pane. It polls `GET /api/session/delegates` with that pane's profile:
every 3 s while a child runs, every 15 s otherwise. It opens no SSE connection.

The layout is stored in `localStorage` (`hermes-webui-panes-v1`) and restored on
reload: pane kind, profile, the open session, and the grid or side-by-side
layout.
- Records are validated on load: pane id, kind, profile name and session id
  shapes.
- At most 4 are kept, and adding a 5th is refused.
- The page reads each pane's current session (URL path) and profile
  (`window.name`) from the pane itself. It never writes into a pane.

## Framing: the only exception

Every response denies framing: `X-Frame-Options: DENY` and CSP
`frame-ancestors 'none'`, both in the enforced policy and the report-only one.
That includes `/panes` itself, `/login`, API responses and static files.

The one exception is the **app shell** (`/`, `/index.html`, `/sessions`,
`/session/<id>`) answering a **pane request**. It gets `X-Frame-Options:
SAMEORIGIN` and `frame-ancestors 'self'`, so the browser still refuses any
parent that is not this origin.

A request is a pane request (`api.pane_view.is_pane_frame_request`) only when
all of these hold:

1. the query has exactly one `pane` parameter, equal to `1`;
2. `Sec-Fetch-Dest`, if sent, is `iframe`;
3. `Sec-Fetch-Site`, if sent, is `same-origin`.

Browsers send `Sec-Fetch-*` only to secure contexts (HTTPS, localhost). On a
plain-HTTP LAN address those checks have nothing to read, and the
browser-enforced `'self'` / `SAMEORIGIN` remains the protection.

Mechanics:
- The shell route calls `mark_pane_frame_response(handler, parsed)` right before
  it writes the response.
- That sets `handler._frame_same_origin_preset = True`.
- `_security_headers` consumes it, like `_csp_extra_img_src_preset`, so a
  keep-alive connection cannot carry it into a later response. Any value other
  than `True` keeps `DENY`.
- `_security_headers` then records `_csp_frame_ancestors_self`.
- `server.py` `end_headers` reads that flag for the report-only header and
  resets it.

The service worker does not handle `?pane=1` navigations. The browser fetches
them itself, so the server sees the browser's own `Sec-Fetch-*` headers. A pane
response is also never stored as the `'./'` offline fallback, and neither is
`/panes`.

What `'self'` allows: any **same-origin, unsandboxed** page can frame a pane,
for example an extension page served by this origin. Sandboxed workspace
previews have an opaque origin and cannot. Cross-origin pages cannot either.

If a pane's auth expires, its redirect to `/login` is refused (`DENY`). The pane
page shows a reload hint, and the pane loads again after signing in.

## Pane mode (`static/pane_mode.js`)

Pane mode is on only when the URL has `pane=1`, the window is framed
(`top !== self`), and the parent is this origin. A cross-origin parent throws on
`parent.location` and leaves it off. Pane mode changes only what would otherwise
leak between panes or exhaust connections:

- **Last session.** The shared last-session key (`hermes-webui-session` in
  `localStorage`) is private to the pane, through one `Storage.prototype` guard
  for that key in that window. A pane never restores the session another window
  or pane wrote last; it opens the session in its URL, or a new chat. It also
  never overwrites the session the single view restores on its next load.
- **Sidebar streams.** The sidebar's live SSE streams stay closed
  (`_sidebarSseBackgrounded()` returns true). A pane's sidebar refreshes on its
  own actions and turns, not live from other clients.
- **URLs.** `history.pushState` / `replaceState` keep `pane=1` on same-origin
  URLs, so an in-pane reload is still a pane request.
- **Entry point.** The multi-pane entry in the profile menu is hidden inside a
  pane.

## Connection budget

HTTP/1.1 browsers allow about 6 connections per host, shared by every tab.

- A pane holds a connection for a chat stream only while a turn runs.
- Panes hold no sidebar streams.
- A window that is not focused already closes its two sidebar streams after 1 s
  (#4151). That covers the single view in another tab while the pane page is
  focused.
- So 4 panes streaming at once use 4 connections and leave room for the pane
  page's polls and the panes' own requests.

Measured with 3 panes streaming at once: the pane page's `fetch` answered in
17 ms. Behind an HTTP/2 reverse proxy the limit does not apply.

## Desktop only

The pane page redirects to the single view on load below 1024 px. If the window
is narrowed later, it shows a notice instead of reloading the panes. The entry
in the profile menu is hidden below 1024 px.

Layout:
- 3 or 4 panes use a 2×2 grid until each column can keep the app's desktop
  layout (3 columns at ≥1960 px, 4 at ≥2600 px).
- "Side by side" forces one row.
