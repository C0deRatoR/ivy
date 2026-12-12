import asyncio
import json

import httpx
import pytest

from homebot import laptop
from homebot.remote import RemoteAgent
from homebot.tools import ToolError
from tests.test_agent import _agent, _reply, _tool_call


@pytest.mark.parametrize(("args", "clean"), [
    ({"action": "suspend"}, {"action": "suspend"}),
    ({"action": "volume_up", "percent": 50}, {"action": "volume_up"}),  # percent only counts for set_volume
    ({"action": "set_volume", "percent": 30}, {"action": "set_volume", "percent": 30}),
])
def test_good_arguments(args: dict[str, object], clean: dict[str, object]) -> None:
    assert laptop.check("laptop_control", args) == clean


@pytest.mark.parametrize(("args", "message"), [
    ({"action": "shutdown"}, "action must be one of"),
    ({"action": "set_volume"}, "percent"),
    ({"action": "set_volume", "percent": 150}, "between 0 and 100"),
])
def test_bad_arguments(args: dict[str, object], message: str) -> None:
    with pytest.raises(ToolError, match=message):
        laptop.check("laptop_control", args)


def _fake_exec(monkeypatch: pytest.MonkeyPatch, outputs: dict[str, tuple[bool, str]] | None = None) -> list[tuple[str, ...]]:
    ran: list[tuple[str, ...]] = []

    async def fake(*cmd: str) -> tuple[bool, str]:
        ran.append(cmd)
        return (outputs or {}).get(cmd[1], (True, ""))

    monkeypatch.setattr(laptop, "_exec", fake)
    return ran


def _run(action: str, **extra: object) -> dict[str, object]:
    return asyncio.run(laptop.run({"id": "c1", "name": "laptop_control", "args": {"action": action, **extra}}))


def test_each_action_runs_its_command(monkeypatch: pytest.MonkeyPatch) -> None:
    ran = _fake_exec(monkeypatch, {"show-user": (True, "15")})
    assert _run("suspend")["ok"] is True
    assert _run("lock") == {"id": "c1", "ok": True, "detail": "locked"}
    _run("volume_down")
    _run("set_volume", percent=30)
    _run("mute")
    assert ran[0] == ("systemd-run", "--user", "--on-active=3s", "systemctl", "suspend")  # after the reply's chime
    assert ran[2] == ("loginctl", "lock-session", "15")  # the graphical session, found by show-user
    assert ran[3] == ("pactl", "set-sink-volume", "@DEFAULT_SINK@", "-10%")
    assert ran[4] == ("pactl", "set-sink-volume", "@DEFAULT_SINK@", "30%")
    assert ran[5] == ("pactl", "set-sink-mute", "@DEFAULT_SINK@", "1")


def test_failures_are_reported_not_raised(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_exec(monkeypatch, {"show-user": (True, "")})
    assert _run("lock")["ok"] is False  # no graphical session
    assert asyncio.run(laptop.run({"id": "c1", "name": "laptop_control", "args": {"action": "reboot"}}))["ok"] is False
    assert asyncio.run(laptop.run("nonsense"))["ok"] is False


def test_laptop_controls_are_offered_only_to_the_laptop() -> None:
    agent, llm, _ = _agent([_reply("Hi."), _reply("Hi."), _reply("Hi.")])

    async def chat() -> None:
        await agent.handle("app:me/laptop", "hi", laptop_tools=True)
        await agent.handle("app:me", "hi", phone_tools=True)
        await agent.handle("voice:speaker", "hi")

    asyncio.run(chat())
    assert "laptop_control" in llm.tools[0] and "open_app" not in llm.tools[0]
    assert "laptop_control" not in llm.tools[1] and "open_app" in llm.tools[1]
    assert "laptop_control" not in llm.tools[2]


def test_laptop_action_round_trip() -> None:
    call = _tool_call("laptop_control", {"action": "suspend"})
    agent, llm, _ = _agent([_reply(tool_calls=[call]), _reply("Done.")])

    async def chat() -> tuple[str, list[dict[str, object]], str]:
        first = await agent.handle("app:me/laptop", "suspend my laptop", laptop_tools=True)
        actions = agent.pending_actions("app:me/laptop")
        return first, actions, await agent.resume("app:me/laptop", {"c1": (True, "suspending in a few seconds")})

    first, actions, reply = asyncio.run(chat())
    assert first == ""
    assert actions == [{"id": "c1", "name": "laptop_control", "args": {"action": "suspend"},
                        "label": "Suspend the laptop", "confirm": False}]
    assert reply == "Done."
    assert llm.sent[1][-1] == {"role": "tool", "tool_call_id": "c1", "content": "Done: suspending in a few seconds"}
    assert "laptop_control" in llm.tools[1]  # still offered after resuming


def test_the_laptop_runs_handed_actions_and_reports_them(monkeypatch: pytest.MonkeyPatch) -> None:
    ran = _fake_exec(monkeypatch)
    seen: list[httpx.Request] = []

    def server(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/api/chat":
            return httpx.Response(200, json={"reply": "", "needs_confirmation": False, "question": None, "actions": [
                {"id": "c1", "name": "laptop_control", "args": {"action": "volume_up"}, "label": "x", "confirm": False}]})
        return httpx.Response(200, json={"reply": "Done.", "needs_confirmation": False, "question": None, "actions": []})

    agent = RemoteAgent(httpx.AsyncClient(transport=httpx.MockTransport(server)), "https://ivy.ts.net", "laptop")
    assert asyncio.run(agent.handle("voice:speaker", "louder")) == "Done."
    assert ran == [("pactl", "set-sink-volume", "@DEFAULT_SINK@", "+10%")]
    assert json.loads(seen[1].content) == {"results": [{"id": "c1", "ok": True, "detail": "done"}]}


def test_media_actions_go_to_the_player_that_is_playing(monkeypatch: pytest.MonkeyPatch) -> None:
    listed = "firefox.instance_1_991|Paused||Instagram\nspotify|Playing|Dhanji|Funk You, Pay Me"
    ran = _fake_exec(monkeypatch, {"-a": (True, listed)})
    assert _run("now_playing")["detail"] == "Paused: Instagram (firefox); Playing: Funk You, Pay Me by Dhanji (spotify)"
    assert _run("media_next") == {"id": "c1", "ok": True, "detail": "skipped to the next track (spotify)"}
    assert ran[-1] == ("playerctl", "-p", "spotify", "next")
    _run("media_pause")
    assert ran[-1] == ("playerctl", "-a", "pause")  # everything that plays


def test_play_resumes_a_paused_player_and_nothing_open_is_said(monkeypatch: pytest.MonkeyPatch) -> None:
    ran = _fake_exec(monkeypatch, {"-a": (True, "brave.instance_2|Paused|Arijit Singh|Kesariya")})
    assert _run("media_play")["detail"] == "playing Kesariya by Arijit Singh (brave)"
    assert ran[-1] == ("playerctl", "-p", "brave.instance_2", "play")
    _fake_exec(monkeypatch, {"-a": (False, "No players found")})
    assert _run("media_previous") == {"id": "c1", "ok": False, "detail": "nothing is open that plays media on the laptop"}
