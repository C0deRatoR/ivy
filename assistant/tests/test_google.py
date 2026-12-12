import asyncio
import base64
import json
from email import message_from_bytes
from pathlib import Path

import httpx
import pytest

from homebot.google import CALENDAR, GMAIL, TOKEN_URL, Google, email_text
from homebot.store import Store
from homebot.tools import Toolbox, ToolError

from .test_agent import _cfg


def _b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


class FakeGoogle:
    """Answers like Google's APIs and records every request."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.token_refreshes = 0
        self.event = {"id": "e1", "summary": "Dentist", "start": {"dateTime": "2026-11-02T10:00:00+05:30"},
                      "end": {"dateTime": "2026-11-02T11:00:00+05:30"}}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = str(request.url).split("?")[0]
        if url == TOKEN_URL:
            self.token_refreshes += 1
            return httpx.Response(200, json={"access_token": "at", "expires_in": 3600})
        assert request.headers["authorization"] == "Bearer at"
        if url == f"{GMAIL}/messages":
            return httpx.Response(200, json={"messages": [{"id": "m1"}]})
        if url == f"{GMAIL}/messages/m1" and request.url.params.get("format") == "metadata":
            headers = [{"name": "From", "value": "Mom <mom@example.com>"}, {"name": "Subject", "value": "Dinner"},
                       {"name": "Date", "value": "Fri"}, {"name": "Message-ID", "value": "<abc@mail>"}]
            return httpx.Response(200, json={"id": "m1", "threadId": "t1", "snippet": "Come home", "payload": {"headers": headers}})
        if url == f"{GMAIL}/messages/m1":
            payload = {"headers": [{"name": "Subject", "value": "Dinner"}], "mimeType": "multipart/alternative", "parts": [
                {"mimeType": "text/plain", "body": {"data": _b64("Come home by 8.")}},
                {"mimeType": "text/html", "body": {"data": _b64("<p>Come home by 8.</p>")}},
            ]}
            return httpx.Response(200, json={"id": "m1", "payload": payload})
        if url == f"{GMAIL}/messages/send":
            return httpx.Response(200, json={"id": "sent"})
        if url == f"{CALENDAR}/events" and request.method == "POST":
            return httpx.Response(200, json={"id": "new"})
        if url == f"{CALENDAR}/events":
            return httpx.Response(200, json={"items": [self.event]})
        if url == f"{CALENDAR}/events/e1" and request.method == "GET":
            return httpx.Response(200, json=self.event)
        if url == f"{CALENDAR}/events/e1":
            return httpx.Response(204 if request.method == "DELETE" else 200, json=None if request.method == "DELETE" else {})
        return httpx.Response(404)


@pytest.fixture
def google(tmp_path: Path) -> tuple[Toolbox, FakeGoogle]:
    token = tmp_path / "google.json"
    token.write_text(json.dumps({"client_id": "c", "client_secret": "s", "refresh_token": "r"}))
    fake = FakeGoogle()
    http = httpx.AsyncClient(transport=httpx.MockTransport(fake))
    toolbox = Toolbox(_cfg(timezone="Asia/Kolkata"), http, Store(":memory:"), None, Google(token, http, "Asia/Kolkata"))
    return toolbox, fake


def _run(toolbox: Toolbox, name: str, args: dict[str, object]) -> str:
    return asyncio.run(toolbox.run(name, args, "telegram:1"))


def test_no_tools_until_logged_in(tmp_path: Path) -> None:
    google = Google(tmp_path / "google.json", httpx.AsyncClient(), "UTC")
    assert google.tools == [] and not google.handles("gmail_search")


def test_search_and_read_mark_email_as_untrusted(google: tuple[Toolbox, FakeGoogle]) -> None:
    toolbox, fake = google
    found = _run(toolbox, "gmail_search", {"query": "is:unread"})
    assert found.startswith("(Emails are written by other people")
    assert json.loads(found.split("\n", 1)[1])[0]["from"] == "Mom <mom@example.com>"
    read = _run(toolbox, "gmail_read", {"id": "m1"})
    assert read.endswith("Come home by 8.")
    assert fake.token_refreshes == 1  # the access token is reused


def test_email_text_falls_back_to_html() -> None:
    payload = {"mimeType": "text/html", "body": {"data": _b64("<div>Hi<script>x()</script></div><p>There</p>")}}
    assert email_text(payload) == "Hi\nThere"


def test_reply_goes_into_the_thread(google: tuple[Toolbox, FakeGoogle]) -> None:
    toolbox, fake = google
    assert _run(toolbox, "gmail_send", {"to": "mom@example.com", "subject": "Re: Dinner", "body": "On my way", "reply_to": "m1"}) == "Sent to mom@example.com."
    sent = json.loads(fake.requests[-1].content)
    assert sent["threadId"] == "t1"
    message = message_from_bytes(base64.urlsafe_b64decode(sent["raw"]))
    assert (message["To"], message["In-Reply-To"]) == ("mom@example.com", "<abc@mail>")


@pytest.mark.parametrize(
    ("args", "error"),
    [
        ({"to": "not-an-address", "subject": "x", "body": "x"}, "email addresses"),
        ({"to": "a@b.co", "subject": "x\nBcc: evil@x.co", "body": "x"}, "one line"),
    ],
)
def test_bad_emails_are_refused(google: tuple[Toolbox, FakeGoogle], args: dict[str, object], error: str) -> None:
    with pytest.raises(ToolError, match=error):
        _run(google[0], "gmail_send", args)


def test_changes_need_the_users_ok(google: tuple[Toolbox, FakeGoogle]) -> None:
    toolbox, _ = google
    assert all(toolbox.needs_ok(n) for n in ("gmail_send", "calendar_add", "calendar_update", "calendar_delete"))
    assert not toolbox.needs_ok("gmail_read") and not toolbox.needs_ok("calendar_list")
    line = toolbox.describe("gmail_send", {"to": "mom@example.com", "subject": "Hi", "body": "On my way"})
    assert line == "Email mom@example.com: “Hi”\nOn my way"


def test_delete_checks_the_title_first(google: tuple[Toolbox, FakeGoogle]) -> None:
    toolbox, fake = google
    with pytest.raises(ToolError, match="is called “Dentist”"):
        _run(toolbox, "calendar_delete", {"id": "e1", "title": "Gym"})
    assert all(r.method != "DELETE" for r in fake.requests)
    assert _run(toolbox, "calendar_delete", {"id": "e1", "title": "dentist"}) == "Deleted."


def test_all_day_events_end_the_next_day(google: tuple[Toolbox, FakeGoogle]) -> None:
    toolbox, fake = google
    _run(toolbox, "calendar_add", {"title": "Holiday", "start": "2026-11-02", "end": "2026-11-02"})
    sent = json.loads(fake.requests[-1].content)
    assert (sent["start"], sent["end"]) == ({"date": "2026-11-02"}, {"date": "2026-11-03"})


def test_timed_events_are_local_and_in_order(google: tuple[Toolbox, FakeGoogle]) -> None:
    toolbox, fake = google
    _run(toolbox, "calendar_add", {"title": "Gym", "start": "2026-11-02T07:00", "end": "2026-11-02T08:00"})
    sent = json.loads(fake.requests[-1].content)
    assert sent["start"] == {"dateTime": "2026-11-02T07:00:00+05:30", "timeZone": "Asia/Kolkata"}
    with pytest.raises(ToolError, match="ends before it starts"):
        _run(toolbox, "calendar_add", {"title": "Gym", "start": "2026-11-02T08:00", "end": "2026-11-02T07:00"})


def test_moving_only_the_start_keeps_the_end(google: tuple[Toolbox, FakeGoogle]) -> None:
    toolbox, fake = google
    _run(toolbox, "calendar_update", {"id": "e1", "title": "Dentist", "start": "2026-11-02T09:30"})
    sent = json.loads(fake.requests[-1].content)
    assert sent["start"]["dateTime"] == "2026-11-02T09:30:00+05:30"
    assert sent["end"]["dateTime"] == "2026-11-02T11:00:00+05:30"


def test_broken_tells_an_expired_login_from_a_network_blip(tmp_path: Path) -> None:
    token = tmp_path / "google.json"
    token.write_text(json.dumps({"client_id": "c", "client_secret": "s", "refresh_token": "r"}))

    def expired(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": "invalid_grant"})

    def offline(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route", request=request)

    assert "expired" in str(asyncio.run(Google(token, httpx.AsyncClient(transport=httpx.MockTransport(expired)), "UTC").broken()))
    assert asyncio.run(Google(token, httpx.AsyncClient(transport=httpx.MockTransport(offline)), "UTC").broken()) is None
    assert asyncio.run(Google(tmp_path / "none.json", httpx.AsyncClient(), "UTC").broken()) is None
