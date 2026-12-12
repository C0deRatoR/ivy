import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

from homebot.app_api import DEVICE_HEADER, LOGIN_HEADER, AppChannel
from homebot.store import Store

ME = {LOGIN_HEADER: "me@example.com"}


class FakeAgent:
    def __init__(self) -> None:
        self.pending = False
        self.seen: list[tuple[str, str]] = []
        self.phone_flags: list[bool] = []
        self.resumed: list[dict[str, tuple[bool, str]]] = []
        self.actions: list[dict[str, object]] = []
        self.asks: list[str] = []

    async def handle(
        self,
        chat_key: str,
        text: str,
        phone_tools: bool = False,
        room_mic: bool = False,
        laptop_tools: bool = False,
        heard_also: tuple[str, ...] | None = None,
    ) -> str:
        self.seen.append((chat_key, text))
        self.heard_also = heard_also
        self.room_mic = room_mic
        self.laptop_tools = laptop_tools
        self.phone_flags.append(phone_tools)
        return f"echo {text}"

    async def resume(self, chat_key: str, results: dict[str, tuple[bool, str]]) -> str:
        self.resumed.append(results)
        self.actions = []
        return "resumed"

    def pending_actions(self, chat_key: str) -> list[dict[str, object]]:
        return self.actions

    def awaiting_confirmation(self, chat_key: str) -> bool:
        return self.pending

    def confirmation_question(self, chat_key: str) -> str | None:
        return f"Do you want to {self.asks[0][:1].lower()}{self.asks[0][1:]}?" if self.asks else None


def _run(test: Callable[[TestClient, FakeAgent, AppChannel], Awaitable[None]], updates: Path | None = None) -> None:
    agent = FakeAgent()
    channel = AppChannel(frozenset({"me@example.com"}), agent, Store(":memory:"), 0, updates)  # type: ignore[arg-type]

    async def go() -> None:
        async with TestClient(TestServer(channel.app)) as client:
            await test(client, agent, channel)

    asyncio.run(go())


def test_requires_tailscale_login() -> None:
    async def test(client: TestClient, agent: FakeAgent, channel: AppChannel) -> None:
        assert (await client.get("/api/me")).status == 401
        assert (await client.get("/api/me", headers={LOGIN_HEADER: "stranger@x.com"})).status == 403
        r = await client.get("/api/me", headers=ME)
        assert r.status == 200 and (await r.json()) == {"login": "me@example.com"}

    _run(test)


def test_chat_validates_and_reports_confirmation() -> None:
    async def test(client: TestClient, agent: FakeAgent, channel: AppChannel) -> None:
        assert (await client.post("/api/chat", headers=ME, data="nope")).status == 400
        assert (await client.post("/api/chat", headers=ME, json={"text": "  "})).status == 400
        assert (await client.post("/api/chat", headers=ME, json={"text": "x" * 5000})).status == 400
        agent.pending, agent.asks = True, ["Pause ad blocking for 1 minute"]
        r = await client.post("/api/chat", headers=ME, json={"text": " lights off "})
        assert (await r.json()) == {
            "reply": "echo lights off", "needs_confirmation": True,
            "question": "Do you want to pause ad blocking for 1 minute?", "actions": [],
        }
        assert agent.seen == [("app:me@example.com", "lights off")]

    _run(test)


def test_inbox_returns_only_new_messages_for_this_user() -> None:
    async def test(client: TestClient, agent: FakeAgent, channel: AppChannel) -> None:
        await channel.send("me@example.com", "first")
        await channel.send("other@example.com", "not mine")
        await channel.send("me@example.com", "second")
        all_mine = (await (await client.get("/api/inbox", headers=ME)).json())["messages"]
        assert [m["text"] for m in all_mine] == ["first", "second"]
        newer = await (await client.get(f"/api/inbox?after={all_mine[0]['id']}", headers=ME)).json()
        assert [m["text"] for m in newer["messages"]] == ["second"]
        assert (await client.get("/api/inbox?after=-1", headers=ME)).status == 400

    _run(test)


def test_chat_passes_phone_flag_and_returns_actions() -> None:
    async def test(client: TestClient, agent: FakeAgent, channel: AppChannel) -> None:
        agent.actions = [{"id": "c1", "name": "open_app", "args": {"name": "YouTube"}, "label": "Open YouTube"}]
        r = await client.post("/api/chat", headers=ME, json={"text": "open youtube", "phone_actions": True})
        assert (await r.json())["actions"][0]["label"] == "Open YouTube"
        await client.post("/api/chat", headers=ME, json={"text": "hi", "phone_actions": "yes"})
        assert agent.phone_flags == [True, False]  # only a real true counts

    _run(test)


def test_spoken_messages_bring_the_other_guesses() -> None:
    async def test(client: TestClient, agent: FakeAgent, channel: AppChannel) -> None:
        body = {"text": "call rahool", "phone_actions": True, "voice": True, "heard_also": ["call rahul", " "]}
        assert (await client.post("/api/chat", headers=ME, json=body)).status == 200
        assert agent.heard_also == ("call rahul",)
        await client.post("/api/chat", headers=ME, json={"text": "typed", "phone_actions": True})
        assert agent.heard_also is None
        for bad in ["call rahul", [1], ["a"] * 5]:
            r = await client.post("/api/chat", headers=ME, json={**body, "heard_also": bad})
            assert r.status == 400

    _run(test)


def test_action_results_are_validated_and_resume_ivy() -> None:
    async def test(client: TestClient, agent: FakeAgent, channel: AppChannel) -> None:
        for bad in ({}, {"results": []}, {"results": [{"id": "c1", "ok": "yes", "detail": ""}]}):
            assert (await client.post("/api/actions", headers=ME, json=bad)).status == 400
        r = await client.post("/api/actions", headers=ME, json={"results": [{"id": "c1", "ok": True, "detail": "opened"}]})
        assert (await r.json())["reply"] == "resumed"
        assert agent.resumed == [{"c1": (True, "opened")}]

    _run(test)


def test_app_update_is_offered_only_once_published(tmp_path: Path) -> None:
    async def test(client: TestClient, agent: FakeAgent, channel: AppChannel) -> None:
        assert (await client.get("/api/app/version", headers=ME)).status == 404
        (tmp_path / "ivy.apk").write_bytes(b"PK apk")
        (tmp_path / "version.json").write_text('{"version_code": 1793000000, "version_name": "1.0.0"}')
        assert (await (await client.get("/api/app/version", headers=ME)).json())["version_code"] == 1793000000
        apk = await client.get("/api/app/apk", headers=ME)
        assert apk.headers["content-type"] == "application/vnd.android.package-archive"
        assert await apk.read() == b"PK apk"
        assert (await client.get("/api/app/apk")).status == 401  # still needs the Tailscale login
        assert (await client.get("/api/app/voice", headers=ME)).status == 404
        (tmp_path / "kokoro-en.zip").write_bytes(b"PK voice")
        assert await (await client.get("/api/app/voice", headers=ME)).read() == b"PK voice"

    _run(test, tmp_path)


def test_a_device_gets_its_own_inbox_but_the_same_owner() -> None:
    async def test(client: TestClient, agent: FakeAgent, channel: AppChannel) -> None:
        laptop = {**ME, "X-Ivy-Device": "laptop"}
        await client.post("/api/chat", headers=laptop, json={"text": "hi"})
        assert agent.seen == [("app:me@example.com/laptop", "hi")]
        await channel.send("me@example.com/laptop", "⏰ Reminder: tea")
        r = await client.get("/api/inbox", headers=laptop)
        assert [m["text"] for m in (await r.json())["messages"]] == ["⏰ Reminder: tea"]
        r = await client.get("/api/inbox", headers=ME)
        assert (await r.json())["messages"] == []  # the phone's inbox is separate
        assert (await client.get("/api/me", headers={**ME, "X-Ivy-Device": "Bad Name!"})).status == 400

    _run(test)


def test_the_laptop_speaker_counts_as_a_room_mic() -> None:
    async def test(client: TestClient, agent: FakeAgent, channel: AppChannel) -> None:
        await client.post("/api/chat", json={"text": "hi"}, headers=ME)
        assert agent.room_mic is False  # the phone app
        await client.post("/api/chat", json={"text": "hi"}, headers={**ME, DEVICE_HEADER: "laptop"})
        assert agent.room_mic is True

    _run(test)


def test_the_laptop_asks_for_its_own_controls() -> None:
    async def test(client: TestClient, agent: FakeAgent, channel: AppChannel) -> None:
        await client.post("/api/chat", json={"text": "hi", "laptop_actions": True}, headers={**ME, DEVICE_HEADER: "laptop"})
        assert agent.laptop_tools is True
        await client.post("/api/chat", json={"text": "hi"}, headers=ME)
        assert agent.laptop_tools is False

    _run(test)
