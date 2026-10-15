import io
import logging
import urllib.error

import pytest

from warestore.infrastructure.steam.cs2_workshop_web import (
    WorkshopSessionError,
    WorkshopWebClient,
    parse_subscription_page,
)

SID = 76561198000000001


def _page(ids, total):
    items = "".join(
        f'<a href="https://steamcommunity.com/sharedfiles/filedetails/?id={i}" class="ugc">'
        f'<div class="workshopItemPreviewHolder ">x</div></a>'
        for i in ids
    )
    return f"<div>Showing 1-30 of {total} entries</div>{items}"


class FakeResponse(io.BytesIO):
    def __init__(self, body: str, status=200):
        super().__init__(body.encode())
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeOpener:
    def __init__(self, pages=None, post_status=200, post_body='{"success":1}', redirect=False,
                 left_after_post=(0,), fail_after_post=False):
        self.pages = pages or {}
        self.post_status = post_status
        self.post_body = post_body
        self.redirect = redirect
        # What each confirm re-read after the POST lists (the last one repeats).
        self.left_after_post = list(left_after_post)
        self.fail_after_post = fail_after_post
        self.posted = False
        self.requests = []

    def open(self, req, timeout=None):
        self.requests.append(req)
        if self.redirect:
            raise urllib.error.HTTPError(req.full_url, 302, "Found", {}, None)
        if req.get_method() == "POST":
            self.posted = True
            return FakeResponse(self.post_body, self.post_status)
        if self.posted:
            if self.fail_after_post:
                raise urllib.error.URLError("down")
            left = self.left_after_post.pop(0) if len(self.left_after_post) > 1 else self.left_after_post[0]
            return FakeResponse(_page([str(i) for i in range(min(left, 30))], left))
        page = int(req.full_url.rsplit("&p=", 1)[1].split("&", 1)[0])
        return FakeResponse(self.pages.get(page, _page([], 0)))


def test_parse_subscription_page():
    ids, total = parse_subscription_page(_page(["11", "22", "11"], 45))
    assert ids == ["11", "22"] and total == 45


def _client(opener, sleeps=None):
    return WorkshopWebClient(SID, "tok", opener=opener,
                             sleep=(sleeps.append if sleeps is not None else lambda _s: None))


def test_clear_all_sends_one_unsubscribe_all_with_matching_sessionid():
    opener = FakeOpener(pages={1: _page([str(i) for i in range(30)], 45)})
    assert _client(opener).clear_all() == (45, 0)
    posts = [r for r in opener.requests if r.get_method() == "POST"]
    assert len(posts) == 1
    assert posts[0].full_url == "https://steamcommunity.com/sharedfiles/unsubscribeall/"
    body = dict(pair.split("=") for pair in posts[0].data.decode().split("&"))
    assert body["appid"] == "730" and body["filetype"] == "18"
    assert f"sessionid={body['sessionid']}" in posts[0].get_header("Cookie")
    # The first page is read twice: the count, then the confirm.
    assert len([r for r in opener.requests if r.get_method() == "GET"]) == 2


def test_confirmed_removal_is_logged(caplog):
    opener = FakeOpener(pages={1: _page(["11", "22"], 8)})
    with caplog.at_level(logging.INFO):
        assert _client(opener).clear_all() == (8, 0)
    assert "unsubscribed from 8, confirmed: Steam now lists 0" in caplog.text


def test_slow_steam_gets_one_more_look_before_counting_failures():
    sleeps = []
    opener = FakeOpener(pages={1: _page(["11"], 8)}, left_after_post=(8, 0))
    assert _client(opener, sleeps).clear_all() == (8, 0)
    assert len(sleeps) == 1


def test_items_still_listed_after_the_retry_count_as_failed(caplog):
    sleeps = []
    opener = FakeOpener(pages={1: _page(["11"], 8)}, left_after_post=(3,))
    with caplog.at_level(logging.INFO):
        assert _client(opener, sleeps).clear_all() == (5, 3)
    assert len(sleeps) == 1
    assert "Steam still lists 3" in caplog.text


def test_unreadable_confirm_keeps_the_count_but_says_so(caplog):
    opener = FakeOpener(pages={1: _page(["11"], 8)}, fail_after_post=True)
    with caplog.at_level(logging.INFO):
        assert _client(opener).clear_all() == (8, 0)
    assert "couldn't re-read to confirm" in caplog.text


def test_nothing_subscribed_sends_nothing():
    opener = FakeOpener(pages={1: _page([], 0)})
    assert _client(opener).clear_all() == (0, 0)
    assert not [r for r in opener.requests if r.get_method() == "POST"]


@pytest.mark.parametrize("status, body", [
    (200, '{"success":2}'),
    (200, "<html>not json</html>"),
    (500, '{"success":1}'),
])
def test_rejected_unsubscribe_all_counts_every_item_failed(status, body):
    opener = FakeOpener(pages={1: _page(["11", "22"], 2)}, post_status=status, post_body=body)
    assert _client(opener).clear_all() == (0, 2)


def test_redirect_means_the_session_was_not_accepted():
    with pytest.raises(WorkshopSessionError):
        _client(FakeOpener(redirect=True)).clear_all()


class VanityOpener(FakeOpener):
    """Profile with a custom URL: /profiles/<id>/ redirects to /id/<name>/."""

    def __init__(self, pages, location="https://steamcommunity.com/id/someone/myworkshopfiles"):
        super().__init__(pages=pages)
        self.location = location

    def open(self, req, timeout=None):
        if req.get_method() == "GET" and "/profiles/" in req.full_url:
            self.requests.append(req)
            raise urllib.error.HTTPError(req.full_url, 302, "Found", {"Location": self.location}, None)
        return super().open(req, timeout)


def test_custom_profile_url_redirect_is_followed():
    opener = VanityOpener(pages={1: _page([str(i) for i in range(30)], 31)})
    assert _client(opener).clear_all() == (31, 0)
    gets = [r.full_url for r in opener.requests if r.get_method() == "GET"]
    assert gets[1].startswith("https://steamcommunity.com/id/someone/myworkshopfiles/?appid=730")
    # The confirm re-read goes straight to the custom-URL path.
    assert len(gets) == 3 and gets[2].startswith("https://steamcommunity.com/id/someone/")


def test_redirect_elsewhere_is_still_a_session_error():
    for loc in ("https://steamcommunity.com/login/home/?goto=x",
                "https://evil.example.com/id/someone/myworkshopfiles",
                "http://steamcommunity.com/id/someone/myworkshopfiles"):
        opener = VanityOpener(pages={}, location=loc)
        with pytest.raises(WorkshopSessionError):
            _client(opener).clear_all()
