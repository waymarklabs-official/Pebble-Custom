"""Presses the phone delivers late (app asleep, ring disconnected): record, but don't act unasked."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

import pytest

from ringhub.catalog import Mode, Skill
from ringhub.config import Config
from ringhub.engine import Engine
from ringhub.late import HELD_KEY, describe_delay
from ringhub.runtime import Runtime

from .conftest import ADMIN_H, NtfyMock, ring_event, signed_request, wait_until

Factory = Callable[..., Any]
LATE = 14 * 60.0


@pytest.fixture
async def rt(make_runtime: Factory) -> Runtime:
    runtime: Runtime = await make_runtime()
    await runtime.catalog.put(Skill.model_validate({
        "id": "tell_family", "name": "Tell family", "icon": "📣", "template": "notify",
        "params": {"message": "Leaving now", "topic": "family"}, "phrases": ["tell the family"]}))
    await bind(runtime, "everywhere", **{"triple-click": "tell_family"})
    return runtime


@pytest.fixture
def engine(rt: Runtime) -> Engine:
    return Engine(rt)


async def bind(rt: Runtime, mode_id: str, **bindings: str) -> None:
    mode = await rt.catalog.mode(mode_id)
    assert mode is not None
    await rt.catalog.put(Mode.model_validate({**mode.model_dump(), "bindings": {**mode.bindings, **bindings}}))


def family_pushes(ntfy: NtfyMock) -> list[dict[str, Any]]:
    return [b for b in ntfy.bodies if b.get("topic") == "family"]


def late_pushes(ntfy: NtfyMock) -> list[dict[str, Any]]:
    return [b for b in ntfy.bodies if "late press" in str(b.get("title", "")).lower()]


# ----------------------------------------------------------------------------- the policy


async def test_a_live_press_acts(rt: Runtime, engine: Engine, ntfy: NtfyMock) -> None:
    assert await engine.handle(ring_event("triple-click", delay=3)) == "tell_family"
    assert [b["message"] for b in family_pushes(ntfy)] == ["Leaving now"]
    assert late_pushes(ntfy) == []


async def test_a_late_press_that_acts_waits_for_run_now(rt: Runtime, engine: Engine, ntfy: NtfyMock) -> None:
    pressed = time.time() - LATE
    await engine.handle(ring_event("triple-click", at=pressed, delay=LATE, delivery="d-1"))
    assert family_pushes(ntfy) == []                                   # nothing was sent to the family
    (push,) = late_pushes(ntfy)
    assert push["title"] == "🕓 Late press not run" and push["priority"] >= 4
    assert "📣 Tell family (14 min late)" in push["message"] and "Pebble app was asleep" in push["message"]
    (button,) = push["actions"]
    assert button["action"] == "http" and button["method"] == "POST" and button["label"] == "Run 📣 Tell family"
    assert urlsplit(button["url"]).path.startswith("/late/")
    (held,) = await rt.late.pending()
    assert held["skill"] == "tell_family" and held["event"]["id"] == "d-1"
    statuses = {(e["gesture"], e["status"]) for e in await rt.store.recent_events()}
    assert ("late", "held") in statuses


async def test_a_late_press_that_records_still_records_at_the_press_time(rt: Runtime, engine: Engine,
                                                                         ntfy: NtfyMock) -> None:
    pressed = time.time() - LATE
    assert await engine.handle(ring_event("click", at=pressed, delay=LATE)) == "moment"
    (note,) = await rt.notes.recent(1)
    assert note.created_at == pytest.approx(pressed, abs=0.01)
    assert late_pushes(ntfy) == []


async def test_a_late_press_uses_the_mode_you_were_in_when_you_pressed(rt: Runtime, engine: Engine) -> None:
    t = time.time()
    await rt.context.arrive("home", at=t - 3600)
    await rt.context.arrive("work", at=t - 60)
    # double = "list" at home, "next" at work: pressed at home, delivered at work.
    assert await engine.handle(ring_event("double-click", at=t - LATE, delay=LATE)) == "list"
    assert await engine.handle(ring_event("double-click", delay=1)) == "next"


async def test_a_late_voice_command_is_held_but_the_words_are_kept(rt: Runtime, engine: Engine,
                                                                    ntfy: NtfyMock) -> None:
    pressed = time.time() - LATE
    await engine.handle(ring_event("single-click-hold", transcript="tell the family", at=pressed, delay=LATE))
    assert family_pushes(ntfy) == []
    (held,) = await rt.late.pending()
    assert held["skill"] == "tell_family" and held["event"]["transcript"] == "tell the family"


async def test_late_threshold_comes_from_config(make_runtime: Factory, make_config: Callable[..., Config],
                                                ntfy: NtfyMock) -> None:
    rt: Runtime = await make_runtime(make_config(ring={"secrets": {"default": "x" * 32}, "late_after_seconds": 600}))
    await rt.catalog.put(Skill.model_validate({"id": "tell_family", "name": "Tell family", "template": "notify",
                                               "params": {"message": "Leaving now", "topic": "family"}}))
    await bind(rt, "everywhere", **{"triple-click": "tell_family"})
    await Engine(rt).handle(ring_event("triple-click", at=time.time() - 300, delay=300))   # 5 min < 10 min
    assert [b["message"] for b in family_pushes(ntfy)] == ["Leaving now"]


async def test_a_burst_of_late_presses_shares_one_notification(rt: Runtime, engine: Engine,
                                                               ntfy: NtfyMock) -> None:
    pressed = time.time() - LATE
    await engine.handle(ring_event("triple-click", at=pressed, delay=LATE))
    await engine.handle(ring_event("triple-click", at=pressed + 30, delay=LATE - 30))
    first, second = late_pushes(ntfy)
    assert first["sequence_id"] == second["sequence_id"]               # updates, doesn't stack
    assert second["title"] == "🕓 2 late presses not run" and len(second["actions"]) == 2
    assert len(await rt.late.pending()) == 2


def test_describe_delay() -> None:
    assert [describe_delay(s) for s in (5, 89, 90, 14 * 60, 2 * 3600, 5400)] == \
        ["5 s", "89 s", "2 min", "14 min", "2 h", "1.5 h"]


# ----------------------------------------------------------------------------- reminders and combos


async def test_a_late_click_does_not_tick_off_a_reminder_that_fired_after_it(rt: Runtime, engine: Engine) -> None:
    r = await rt.reminders.add("Feed the cat", "time", due_at=time.time())
    await rt.memory.fire(r.id)
    outcome = await engine.handle(ring_event("click", at=time.time() - LATE, delay=LATE))
    assert outcome == "moment"
    assert (await rt.reminders.get(r.id)).status == "fired"           # type: ignore[union-attr]
    assert await engine.handle(ring_event("click", delay=1)) == "reminder-done"


async def test_presses_minutes_apart_never_form_a_combo(rt: Runtime, ntfy: NtfyMock) -> None:
    await rt.catalog.put(Skill.model_validate({"id": "combo", "name": "Combo", "template": "note",
                                               "params": {"text": "combo!"}}))
    await bind(rt, "everywhere", **{"double-click+click": "combo"})
    eng = Engine(rt)
    await eng.start()
    try:
        t = time.time()
        # Both arrive back to back (a burst), but were pressed ten minutes apart.
        await eng.submit(ring_event("double-click", at=t - 600, delay=600))
        await eng.submit(ring_event("click", at=t - 1, delay=1))
        await eng.combos.flush()
        await eng._queue.join()
        details = [e["detail"] for e in await rt.store.recent_events()]
        assert not any("combo" in d for d in details), details
        # Pressed together, they still combine.
        await eng.submit(ring_event("double-click", at=t))
        await eng.submit(ring_event("click", at=t + 0.3))
        await eng.combos.flush()
        await eng._queue.join()
        assert any(d.endswith(": combo") for d in [e["detail"] for e in await rt.store.recent_events()])
    finally:
        await eng.stop()


# ----------------------------------------------------------------------------- over HTTP


def services(c: Any) -> Any:
    return c.app.state.services


def test_late_webhook_is_measured_with_the_phones_own_clock(make_client: Factory, ntfy: NtfyMock) -> None:
    c = make_client()
    rt: Runtime = services(c).runtime
    c.portal.call(rt.catalog.put, Skill.model_validate({  # type: ignore[attr-defined]
        "id": "tell_family", "name": "Tell family", "icon": "📣", "template": "notify",
        "params": {"message": "Leaving now", "topic": "family"}}))
    mode = c.portal.call(rt.catalog.mode, "everywhere")  # type: ignore[attr-defined]
    c.portal.call(rt.catalog.put, Mode.model_validate(  # type: ignore[attr-defined]
        {**mode.model_dump(), "bindings": {**mode.bindings, "triple-click": "tell_family"}}))
    # Pressed 14 minutes ago, signed now: accepted (fresh signature), but late.
    body, headers = signed_request("triple-click", happened_ms=int((time.time() - LATE) * 1000))
    assert c.post("/ring", content=body, headers=headers).json() == {"ok": True}
    held = wait_until(lambda: [e for e in c.get("/api/v1/events", headers=ADMIN_H).json() if e["status"] == "held"])
    assert held[0]["detail"].startswith("14 min late: held tell_family")
    assert family_pushes(ntfy) == []
    # The phone's clock runs 200 s behind the hub's (inside the signing window): a live press,
    # timed by that same clock, must not look late.
    behind = int(time.time()) - 200
    body, headers = signed_request("triple-click", ts=behind, happened_ms=behind * 1000)
    assert c.post("/ring", content=body, headers=headers).json() == {"ok": True}
    assert [b["message"] for b in wait_until(lambda: family_pushes(ntfy))] == ["Leaving now"]


def test_run_now_link_runs_once(make_client: Factory, ntfy: NtfyMock) -> None:
    c = make_client()
    svc = services(c)
    portal = c.portal  # type: ignore[attr-defined]
    rt: Runtime = svc.runtime
    portal.call(rt.catalog.put, Skill.model_validate({
        "id": "tell_family", "name": "Tell family", "icon": "📣", "template": "notify",
        "params": {"message": "Leaving now", "topic": "family"}}))
    skill = portal.call(rt.catalog.skill, "tell_family")
    entry = portal.call(lambda: rt.late.hold(skill, {"_late": LATE, "event": {"id": "d-9"}}, via="triple"))
    url = rt.links.sign(f"/late/{entry['id']}/run", ttl_seconds=60)
    path = f"{urlsplit(url).path}?{urlsplit(url).query}"
    assert c.get(path).status_code == 200 and family_pushes(ntfy) == []    # previews never act
    assert c.post(path).json() == {"ok": True, "ran": "tell_family"}
    assert [b["message"] for b in family_pushes(ntfy)] == ["Leaving now"]
    assert c.post(path).json() == {"ok": True, "note": "already run or expired"}
    assert c.post(f"/late/{entry['id']}/run?exp=9999999999&sig={'0' * 32}").status_code == 403
    assert portal.call(rt.store.get, HELD_KEY) == []
