import asyncio
import json
from types import SimpleNamespace

from aiohttp.test_utils import TestClient, TestServer

from homebot import safety
from homebot.app_api import AppChannel
from homebot.store import Store
from homebot.trainer import Trainer, parse
from tests.test_app_api import ME, FakeAgent

GOOD = {
    "answer": "Squat moved again. Keep the depth.", "create_routines": [], "replace_routines": [],
    "delete_routine_ids": [], "log_food": [], "delete_entry_ids": [], "set_targets": None, "log_weight_kg": None, "remember": [],
}
# What the endpoint returns for GOOD: the facts to remember are replaced by what was saved.
KEPT = {**{k: v for k, v in GOOD.items() if k != "remember"}, "remembered": []}


class FakeCompletions:
    def __init__(self, replies: list[str]) -> None:
        self.replies = replies
        self.calls: list[dict[str, object]] = []

    async def create(self, **kwargs: object) -> SimpleNamespace:
        self.calls.append(kwargs)
        message = SimpleNamespace(content=self.replies.pop(0))
        return SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=None, model="m")


def _trainer(replies: list[str]) -> tuple[Trainer, FakeCompletions]:
    completions = FakeCompletions(replies)
    client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    return Trainer(client, ("m",), Store(":memory:"), {}), completions  # type: ignore[arg-type]


def test_parse_keeps_valid_changes_and_drops_bad_ones() -> None:
    reply = parse(json.dumps({
        "answer": " Swap the stalled curl. ",
        "replace_routines": [
            {"routine_id": 4, "name": "Pull", "exercises": [
                {"name": "Hammer Curl", "sets": 3, "reps_low": 8, "reps_high": 12},
                {"name": "Bad", "sets": 0, "reps_low": 8, "reps_high": 12},  # no sets
                {"name": "Backwards", "sets": 3, "reps_low": 12, "reps_high": 8},
            ]},
            {"routine_id": True, "name": "Bool id", "exercises": []},
            "nonsense",
        ],
    }))
    assert reply is not None
    assert reply["answer"] == "Swap the stalled curl."
    assert reply["replace_routines"] == [
        {"routine_id": 4, "name": "Pull", "exercises": [{"name": "Hammer Curl", "sets": 3, "reps_low": 8, "reps_high": 12}]},
    ]
    assert reply["log_food"] == [] and reply["set_targets"] is None
    assert parse("```json\n" + json.dumps(GOOD) + "\n```") == GOOD
    assert parse("not json") is None
    assert parse(json.dumps({"answer": ""})) is None
    assert parse(json.dumps({"answer": "x" * 701})) is None


def test_food_comes_back_as_names_and_grams_only() -> None:
    reply = parse(json.dumps({
        "answer": "Log this lunch.",
        "log_food": [
            {"meal_type": "lunch", "items": [
                {"name": "roti", "grams": 80, "kcal": 9999},  # calories are the app's job
                {"name": "dal tadka", "grams": 5000},  # not a portion
            ]},
            {"meal_type": "brunch", "items": [{"name": "poha", "grams": 150}]},
        ],
        "create_routines": [{"name": "Push", "exercises": [{"name": "Bench Press", "sets": 3, "reps_low": 8, "reps_high": 12}]}],
        "set_targets": {"kcal": 2800, "protein_g": 140, "carbs_g": 380, "fat_g": 75},
        "log_weight_kg": 64.2,
        "delete_entry_ids": [3, -1, "x"],
    }))
    assert reply is not None
    assert reply["log_food"] == [{"meal_type": "lunch", "items": [{"name": "roti", "grams": 80.0}]}]
    assert reply["create_routines"][0]["name"] == "Push"  # type: ignore[index]
    assert reply["set_targets"] == {"kcal": 2800, "protein_g": 140, "carbs_g": 380, "fat_g": 75}
    assert reply["log_weight_kg"] == 64.2
    assert reply["delete_entry_ids"] == [3]
    assert parse(json.dumps({"answer": "x", "set_targets": {"kcal": 200, "protein_g": 1, "carbs_g": 1, "fat_g": 1}}))["set_targets"] is None  # type: ignore[index]


def test_data_is_marked_untrusted_and_a_bad_reply_is_retried_once() -> None:
    trainer, completions = _trainer(["oops", json.dumps(GOOD)])
    reply = asyncio.run(trainer.coach("me", "chat", {"routines": []}, [("user", "Why am I stuck on bench?")]))
    assert reply == KEPT
    first = completions.calls[0]["messages"]
    assert first[1]["content"].startswith(safety.UNTRUSTED)  # type: ignore[index]
    assert first[2] == {"role": "user", "content": "Why am I stuck on bench?"}  # type: ignore[index]
    assert len(completions.calls) == 2


def _run(test, trainer: Trainer | None) -> None:  # type: ignore[no-untyped-def]
    channel = AppChannel(frozenset({"me@example.com"}), FakeAgent(), Store(":memory:"), 0, None, trainer)  # type: ignore[arg-type]

    async def go() -> None:
        async with TestClient(TestServer(channel.app)) as client:
            await test(client)

    asyncio.run(go())


def test_endpoint_validates_before_calling_the_model() -> None:
    trainer, completions = _trainer([json.dumps(GOOD)])

    async def test(client: TestClient) -> None:
        post = lambda body: client.post("/api/trainer", headers=ME, json=body)  # noqa: E731
        assert (await post({"kind": "dance", "data": {}})).status == 400
        assert (await post({"kind": "weekly", "data": "x"})).status == 400
        assert (await post({"kind": "weekly", "data": {"x": "y" * 21000}})).status == 400
        assert (await post({"kind": "chat", "data": {}, "turns": []})).status == 400
        assert (await post({"kind": "chat", "data": {}, "turns": [{"role": "admin", "text": "hi"}]})).status == 400
        assert completions.calls == []
        r = await post({"kind": "weekly", "data": {"week": 1}})
        assert r.status == 200 and await r.json() == KEPT

    _run(test, trainer)


def test_endpoint_without_a_trainer_says_so() -> None:
    async def test(client: TestClient) -> None:
        r = await client.post("/api/trainer", headers=ME, json={"kind": "plan", "data": {}})
        assert r.status == 404

    _run(test, None)


def test_the_chat_and_what_she_learns_outlive_the_session() -> None:
    first = {**GOOD, "answer": "Swapped in leg press.", "remember": ["Knees hurt on barbell squats", "x"]}
    second = {**GOOD, "answer": "Leg press it is.", "remember": ["knees hurt on barbell squats"]}
    trainer, completions = _trainer([json.dumps(first), json.dumps(second), json.dumps(GOOD)])

    reply = asyncio.run(trainer.coach("me", "chat", {}, [("user", "Squats hurt my knees")]))
    assert reply["remembered"] == [{"id": 1, "text": "Knees hurt on barbell squats"}]  # "x" is too short to be a fact
    # A later session sends only its new message; the server supplies the rest.
    reply = asyncio.run(trainer.coach("me", "chat", {}, [("user", "What's on Lower A now?")]))
    assert reply["remembered"] == []  # already known, whatever the case
    sent = completions.calls[1]["messages"]
    assert "Knees hurt on barbell squats" in sent[0]["content"]  # type: ignore[index]
    assert [m["content"] for m in sent[2:]] == ["Squats hurt my knees", "Swapped in leg press.", "What's on Lower A now?"]  # type: ignore[index]

    # A note is kept apart from the chat, and comes back to her as something to follow up on.
    asyncio.run(trainer.coach("me", "weekly", {}, []))
    assert trainer.history("me", 10)[-1] == {"who": "ivy", "text": "Leg press it is."}
    assert "[weekly] Squat moved again." in trainer._system_prompt("trainer-notes:me")


def test_history_and_forget_endpoints() -> None:
    trainer, _ = _trainer([json.dumps({**GOOD, "remember": ["Trains at 7 am"]})])

    async def test(client: TestClient) -> None:
        r = await client.post("/api/trainer", headers=ME, json={"kind": "chat", "data": {}, "turns": [{"role": "user", "text": "I train at 7"}]})
        memory_id = (await r.json())["remembered"][0]["id"]
        r = await client.get("/api/trainer/history", headers=ME)
        assert [m["who"] for m in (await r.json())["messages"]] == ["user", "ivy"]
        assert (await client.get("/api/trainer/history?limit=0", headers=ME)).status == 400
        assert (await client.post("/api/trainer/forget", headers=ME, json={"id": memory_id})).status == 200
        assert (await client.post("/api/trainer/forget", headers=ME, json={"id": memory_id})).status == 404

    channel = AppChannel(frozenset({"me@example.com"}), FakeAgent(), trainer.store, 0, None, trainer)  # type: ignore[arg-type]

    async def go() -> None:
        async with TestClient(TestServer(channel.app)) as client:
            await test(client)

    asyncio.run(go())


def test_the_reply_schema_is_strict_everywhere() -> None:
    from homebot.trainer import REPLY_SCHEMA, RESPONSE_FORMAT

    def walk(node: object) -> None:
        if isinstance(node, dict):
            if node.get("type") == "object":
                assert node["additionalProperties"] is False
                assert sorted(node["required"]) == sorted(node["properties"])
            assert not {"minimum", "maximum", "minLength", "maxLength"} & set(node)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(REPLY_SCHEMA)
    assert sorted(REPLY_SCHEMA["required"]) == sorted(parse(json.dumps(GOOD)))  # type: ignore[arg-type]
    trainer, completions = _trainer([json.dumps(GOOD)])
    asyncio.run(trainer.coach("me", "weekly", {}, []))
    assert completions.calls[0]["response_format"] == RESPONSE_FORMAT
