"""Event pipeline: combos -> ordered queue -> attention -> mode -> binding -> skill -> feedback."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import Any

from .actions.base import ActionError
from .combos import ComboEngine
from .feedback import cap
from .late import LATE_FLAG, describe_delay
from .models import Gesture, RingEvent
from .modes import binding
from .runtime import Runtime

log = logging.getLogger(__name__)

LATE_DELIVERY_SECONDS = 60
"""An event older than this is resolved against where you were when it happened (place, focus),
not where you are when it arrives."""
CLOCK_SLACK_SECONDS = 3.0
"""Phone and hub clocks differ a little: a press this close before a reminder still answers it."""

_LABEL = {
    "click": "click", "double-click": "double", "triple-click": "triple",
    "single-click-hold": "hold", "double-click-hold": "click-hold",
}


def label(key: str) -> str:
    return "+".join(_LABEL.get(p, p) for p in key.split("+"))


class Engine:
    """Handles events strictly in arrival order, so "triple (switch mode), click" always sees
    the new mode even if the first skill takes a moment."""

    def __init__(self, rt: Runtime) -> None:
        self.rt = rt
        self._window = rt.config.ring.combo_window_ms / 1000
        self.combos = ComboEngine([], self._window, self._enqueue)
        self._combo_version = -1
        self._queue: asyncio.Queue[RingEvent] = asyncio.Queue(maxsize=256)
        self._worker: asyncio.Task[None] | None = None

    async def start(self) -> None:
        await self.rt.scheduler.restore()
        await self.rt.memory.reconcile()
        await self.rt.memory.schedule_digest()
        await self.rt.context.resume()
        self._worker = asyncio.create_task(self._run(), name="ringhub-engine")

    async def stop(self) -> None:
        await self.combos.flush()
        await self._queue.join()
        if self._worker:
            self._worker.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._worker

    async def _sync_combos(self) -> None:
        if self._combo_version == self.rt.catalog.version:
            return
        sequences = {tuple(Gesture(g) for g in key.split("+"))
                     for m in await self.rt.catalog.modes() for key in m.bindings if "+" in key}
        await self.combos.flush()
        self.combos = ComboEngine(sequences, self._window, self._enqueue)
        self._combo_version = self.rt.catalog.version

    async def submit(self, event: RingEvent) -> None:
        await self._sync_combos()
        if event.gesture.is_voice:
            # Voice arrives late (after transcription); resolve pending clicks first.
            await self.combos.flush()
            await self._enqueue(event.with_sequence((event.gesture,)))
        else:
            await self.combos.feed(event)

    async def _enqueue(self, event: RingEvent) -> None:
        try:
            self._queue.put_nowait(event)
        except asyncio.QueueFull:
            log.error("event queue full; dropping %s", event.delivery_id)

    async def _run(self) -> None:
        while True:
            event = await self._queue.get()
            try:
                await self.handle(event)
            except Exception:  # the worker must survive anything a skill does
                log.exception("unhandled error processing %s", event.delivery_id)
            finally:
                self._queue.task_done()

    # ------------------------------------------------------------------ handling

    async def handle(self, event: RingEvent) -> str:
        """Process one (combo-resolved) event. Returns a short outcome string for logs/tests."""
        rt = self.rt
        key = "+".join(g.value for g in (event.sequence or (event.gesture,)))
        said_at = event.occurred_at.timestamp()
        late = event.delay_seconds >= rt.config.ring.late_after_seconds
        ctx = await rt.context.snapshot()
        if late or time.time() - said_at > LATE_DELIVERY_SECONDS:
            for k in ("place", "focus"):
                ctx[k] = await rt.context.value_at(k, said_at)

        if key in ("click", "double-click"):
            handled = await self._attention(key, event)
            if handled is not None:
                return handled

        res = await rt.resolution(ctx)
        modes = await rt.catalog.modes()
        skill_id, _ = binding(modes, res.mode, key)
        if skill_id is None and event.gesture.is_voice:
            skill_id = "capture" if event.gesture is Gesture.HOLD else "journal"  # voice is never dropped
        if skill_id is None:
            await rt.store.log_event(delivery_id=event.delivery_id, gesture=label(key),
                                     detail=f"{res.mode.id}: unbound", status="unmatched")
            await rt.feedback.say(f"{res.mode.icon} {res.mode.name}: nothing on {label(key)}",
                                  level=cap("quiet", res.mode.feedback))
            return "unbound"

        variables: dict[str, Any] = {
            "now": rt.now(),
            "event": event.as_template_vars(),
            "mode": res.mode.id,
            "mode_name": res.mode.name,
            "feedback": res.mode.feedback,
            "place": ctx.get("place"),
            "context": ctx,
            "state": await rt.store.all_state(),
        }
        detail = f"{res.mode.id}: {skill_id}"
        if late:
            variables[LATE_FLAG] = event.delay_seconds
            detail += f" ({describe_delay(event.delay_seconds)} late)"
        try:
            await rt.run_skill(skill_id, variables, via=f"{label(key)} in {res.mode.name}")
        except Exception as e:
            await self._report_failure(event, key, detail, e)
            return f"error: {e}"
        log.info("%s -> %s ok", label(key), detail)
        await rt.store.log_event(delivery_id=event.delivery_id, gesture=label(key), detail=detail, status="ok")
        return skill_id

    async def _attention(self, key: str, event: RingEvent) -> str | None:
        """Right after a reminder fires (or a capture is saved), the ring answers *that*.

        click: marks a just-fired reminder done. double: acts on whichever happened most recently,
        snoozing the reminder or undoing the capture.
        """
        rt = self.rt
        slots = await rt.memory.attention_slots()
        reminder, capture = slots.get("reminder"), slots.get("capture")
        # A press only answers what had already happened when it was pressed: a click that sat in
        # the phone's queue must not tick off a reminder that fired after it.
        pressed = event.occurred_at.timestamp() + CLOCK_SLACK_SECONDS
        if reminder is not None and pressed < float(reminder.get("at") or 0):
            reminder = None
        if capture is not None and pressed < float(capture.get("at") or 0):
            capture = None
        if key == "double-click" and capture and isinstance(capture.get("ref"), dict) and (
                reminder is None or float(capture["at"]) >= float(reminder["at"])):
            msg = await rt.memory.undo_last_capture(capture["ref"])
            await rt.feedback.say(msg, level="quiet")
            await rt.store.log_event(delivery_id=event.delivery_id, gesture="double", detail="undo capture",
                                     status="ok")
            return "undo"
        if reminder is None:
            return None
        rid = str(reminder.get("ref"))
        r = await (rt.memory.done(rid) if key == "click" else rt.memory.snooze(rid))
        if r is None:  # already handled elsewhere (dashboard, push button): forget it, run the mode
            await rt.memory.clear_attention("reminder", rid)
            return None
        done = key == "click"
        await rt.feedback.say(f"{'✅ Done' if done else '😴 Snoozed 10 min'} · {r.text}", level="quiet")
        await rt.store.log_event(delivery_id=event.delivery_id, gesture=label(key),
                                 detail=f"reminder {rid} {'done' if done else 'snoozed'}", status="ok")
        return "reminder-done" if done else "reminder-snoozed"

    async def _report_failure(self, event: RingEvent, key: str, detail: str, err: Exception) -> None:
        if isinstance(err, ActionError):
            log.warning("%s -> %s failed: %s", label(key), detail, err)
        else:
            log.exception("%s -> %s crashed", label(key), detail)
        await self.rt.store.log_event(delivery_id=event.delivery_id, gesture=label(key), detail=detail,
                                      status="error", error=str(err))
        saved = ""
        if event.gesture.is_voice and (event.transcript or event.audio_path):
            # Whatever went wrong, never lose what was said.
            try:
                await self.rt.notes.add(event.transcript or "(voice memo)", kind="note",
                                        created_at=event.occurred_at.timestamp(),
                                        place=await self.rt.context.value_at("place", event.occurred_at.timestamp()),
                                        audio=str(event.audio_path) if event.audio_path else None,
                                        source=event.delivery_id)
                saved = "\nYour words were saved as a note."
            except Exception:
                log.exception("could not save fallback note for %s", event.delivery_id)
        if self.rt.config.notify_on_error:
            # Silent failure is the worst UX for a screenless button: always say something.
            await self.rt.feedback.say(str(err)[:500] + saved, title=f"⚠️ {label(key)} failed", level="error",
                                       tags=["warning"])


