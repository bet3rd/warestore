# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 bet3rd
# Approach ported from fakearchie/nfatool (MIT) — https://github.com/fakearchie/nfatool

"""Remove an account's CS2 Workshop subscriptions on steamcommunity.

Counts them from the first subscriptions page, then sends the site's own
"Unsubscribe From All" request — one POST, however many items there are — and
re-reads the page to confirm Steam lists none.

Uses the web access token minted over the account's own CM session. Redirects
are never followed: an expired/unaccepted session answers with a 3xx, and
following it could carry the cookie off-site.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request

logger = logging.getLogger(__name__)

_APP_ID = 730
_COMMUNITY = "https://steamcommunity.com"
_LIST_PATH = "/profiles/{sid}/myworkshopfiles/"
_LIST_QUERY = "?appid=730&browsefilter=mysubscriptions&numperpage=30&p={page}&l=english"
# A profile with a custom URL redirects /profiles/<id>/... to /id/<name>/...;
# that is the only redirect we follow.
_VANITY_PATH_RE = re.compile(r"^/id/[^/]+/myworkshopfiles/?$")
_UNSUB_ALL_URL = "https://steamcommunity.com/sharedfiles/unsubscribeall/"
# What the subscriptions page's "Unsubscribe From All" button sends.
_UNSUB_ALL_FILETYPE = 18
_ID_RE = re.compile(r'filedetails/\?id=(\d+)"[^>]*><div class="workshopItemPreviewHolder')
_TOTAL_RE = re.compile(r"of ([\d,]+) entries")
# Steam may take a moment to drop the items; the confirm re-read waits this
# long once before trusting a non-zero count.
_CONFIRM_RETRY_DELAY = 2.0


class WorkshopSessionError(Exception):
    """steamcommunity redirected — the minted session was not accepted."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # urllib then raises HTTPError for the 3xx


def parse_subscription_page(html: str) -> tuple[list[str], int | None]:
    ids = list(dict.fromkeys(_ID_RE.findall(html)))
    total = _TOTAL_RE.search(html)
    return ids, int(total.group(1).replace(",", "")) if total else None


class WorkshopWebClient:
    def __init__(self, steamid: int, access_token: str, *, opener=None, sleep=time.sleep) -> None:
        self._steamid = steamid
        self._sleep = sleep
        self._sessionid = secrets.token_hex(12)
        self._list_path = _LIST_PATH.format(sid=steamid)  # /id/<name>/... once redirected
        login = urllib.parse.quote(f"{steamid}||{access_token}", safe="")
        self._cookie = f"steamLoginSecure={login}; sessionid={self._sessionid}"
        self._opener = opener or urllib.request.build_opener(_NoRedirect)

    def _open(self, req: urllib.request.Request):
        req.add_header("Cookie", self._cookie)
        req.add_header("User-Agent", "Mozilla/5.0")
        return self._opener.open(req, timeout=20)

    def _vanity_path(self, exc: urllib.error.HTTPError) -> str | None:
        """The /id/<name>/myworkshopfiles/ path a custom-URL profile redirects to,
        or None when the redirect goes anywhere else (e.g. a login page)."""
        location = urllib.parse.urlsplit((exc.headers or {}).get("Location", "") or "")
        if location.scheme == "https" and location.netloc == "steamcommunity.com" \
                and _VANITY_PATH_RE.match(location.path):
            return location.path.rstrip("/") + "/"
        return None

    def _fetch_page(self, path: str, page: int) -> tuple[str, str]:
        """(html, path) — the path changes once if the profile has a custom URL."""
        req = urllib.request.Request(_COMMUNITY + path + _LIST_QUERY.format(page=page))
        try:
            with self._open(req) as resp:
                return resp.read().decode("utf-8", "replace"), path
        except urllib.error.HTTPError as exc:
            if not 300 <= exc.code < 400:
                raise
            vanity = self._vanity_path(exc)
            if vanity is None or vanity == path:
                raise WorkshopSessionError("subscriptions page redirected") from exc
        return self._fetch_page(vanity, page)

    def subscription_count(self) -> int:
        html, self._list_path = self._fetch_page(self._list_path, 1)
        ids, total = parse_subscription_page(html)
        return total if total is not None else len(ids)

    def unsubscribe_all(self) -> bool:
        body = urllib.parse.urlencode({
            "sessionid": self._sessionid,
            "appid": _APP_ID,
            "filetype": _UNSUB_ALL_FILETYPE,
        }).encode()
        req = urllib.request.Request(_UNSUB_ALL_URL, data=body, method="POST")
        try:
            with self._open(req) as resp:
                if not 200 <= resp.status < 300:
                    return False
                reply = json.loads(resp.read().decode("utf-8", "replace") or "null")
        except (urllib.error.URLError, OSError, ValueError) as exc:
            logger.debug("workshop: unsubscribe all failed: %s", type(exc).__name__)
            return False
        return isinstance(reply, dict) and reply.get("success") == 1

    def clear_all(self) -> tuple[int, int]:
        """(removed, failed): one unsubscribe-all, counted from the first page
        and confirmed by re-reading it."""
        sid = str(self._steamid)[-6:]
        count = self.subscription_count()
        if count == 0:
            logger.info("workshop: …%s — no subscriptions", sid)
            return 0, 0
        if not self.unsubscribe_all():
            logger.warning("workshop: …%s — Steam refused to unsubscribe from %d", sid, count)
            return 0, count
        left = self._remaining()
        if left:
            self._sleep(_CONFIRM_RETRY_DELAY)
            left = self._remaining()
        if left is None:
            logger.info("workshop: …%s — unsubscribed from %d (couldn't re-read to confirm)", sid, count)
            return count, 0
        if left:
            logger.warning("workshop: …%s — unsubscribed from %d, but Steam still lists %d", sid, count, left)
            return max(0, count - left), left
        logger.info("workshop: …%s — unsubscribed from %d, confirmed: Steam now lists 0", sid, count)
        return count, 0

    def _remaining(self) -> int | None:
        """Subscriptions Steam lists now, or None if the page couldn't be read."""
        try:
            return self.subscription_count()
        except (urllib.error.URLError, OSError, WorkshopSessionError) as exc:
            logger.debug("workshop: confirm re-read failed: %s", type(exc).__name__)
            return None
