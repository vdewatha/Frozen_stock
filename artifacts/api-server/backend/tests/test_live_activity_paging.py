"""The live activity history is read with the documented cursor.

The answer is a bare list without a next-page token. The next page is asked for
with the id of the last activity of the page before, at most 100 at a time.
https://docs.alpaca.markets/docs/account-activities
"""
import pytest

from app.services.live_broker import AlpacaLiveClient, LiveBrokerUnavailable


class PagedClient(AlpacaLiveClient):
    """Answers as documented: newest first, ending before the activity of the token."""

    def __init__(self, count: int):
        self.history = [self._row(number) for number in range(count, 0, -1)]
        self.tokens: list[str | None] = []

    @staticmethod
    def _row(number: int) -> dict:
        return {"id": f"20260916{number:09d}::fee", "activity_type": "FEE", "net_amount": "-0.01", "date": "2026-09-16"}

    def _request_response(self, method, path, *, params=None, payload=None):
        assert (method, path, params["direction"], params["page_size"]) == (
            "GET", "/v2/account/activities", "desc", "100")
        self.tokens.append(params.get("page_token"))
        return self.page(params.get("page_token")), {}

    def page(self, token):
        start = 0 if token is None else [row["id"] for row in self.history].index(token) + 1
        return self.history[start:start + 100]


@pytest.mark.parametrize("count, requests", [(0, 1), (1, 1), (99, 1), (100, 2), (101, 2), (150, 2), (200, 3), (250, 3)])
def test_the_whole_history_is_read(count, requests):
    client = PagedClient(count)
    assert client.activities() == client.history
    assert len(client.tokens) == requests


def test_the_cursor_is_the_last_activity_of_the_page_before():
    client = PagedClient(250)
    client.activities()
    assert client.tokens == [None, client.history[99]["id"], client.history[199]["id"]]


def _refused(client, message):
    with pytest.raises(LiveBrokerUnavailable, match=message):
        client.activities()


def test_a_cursor_that_is_ignored_is_refused():
    client = PagedClient(150)
    client.page = lambda _token: client.history[:100]
    _refused(client, "did not advance")


def test_a_page_that_only_repeats_known_activities_is_refused():
    client = PagedClient(300)
    pages = iter([client.history[:100], client.history[100:200], client.history[50:150]])
    client.page = lambda _token: next(pages)
    _refused(client, "did not advance")


def test_an_identical_repeat_counts_once_and_a_different_one_is_refused():
    client = PagedClient(150)
    pages = {None: client.history[:100], client.history[99]["id"]: client.history[99:]}
    client.page = pages.__getitem__
    assert client.activities() == client.history

    pages[client.history[99]["id"]] = [{**client.history[99], "net_amount": "-5"}, *client.history[100:]]
    _refused(client, "conflicting")


@pytest.mark.parametrize("page", [
    None, {"message": "error"}, {"activities": None}, ["text"], [{"activity_type": "FEE"}], [{"id": " "}],
    [PagedClient._row(number) for number in range(101)],
], ids=["none", "error", "empty-envelope", "no-record", "no-id", "blank-id", "too-long"])
def test_an_answer_that_is_no_history_is_refused(page):
    client = PagedClient(0)
    client.page = lambda _token: page
    _refused(client, "response is invalid|lacks an identifier")


def test_a_history_longer_than_the_page_limit_is_refused():
    client = PagedClient(0)
    client.page = lambda _token: [client._row(10**8 - 100 * len(client.tokens) - n) for n in range(100)]
    _refused(client, "exceeded safe page limit")
    assert len(client.tokens) == 100
