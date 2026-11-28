"""Presses that reach the hub long after they happened.

The Index app queues a press when it can't deliver it (the app was suspended, the ring was
disconnected, the network was down) and sends it later, with the time it was pressed, on every
retry. A burst of old presses can arrive at once when the app is opened again.

A late press still records what it should (notes, moments, logs keep their real time). But a
skill that acts on the world (car, garage, messages, webhooks, Shortcuts, TV) is *held*: you get a
push that says what didn't run, with a button to run it now. Nobody wants the trunk to open
twenty minutes after they walked away from the car.
"""

from __future__ import annotations

import json
import logging
import secrets
import time
from datetime import datetime
from typing import TYPE_CHECKING, Any

from .catalog import Skill

if TYPE_CHECKING:
    from .runtime import Runtime

log = logging.getLogger(__name__)

HELD_KEY = "late.held"
HOLD_TTL_SECONDS = 3600
"""How long the "Run now" button keeps working."""
BURST_SECONDS = 300
"""Held presses this close together share one notification (it's replaced, not repeated)."""
MAX_HELD = 20
LATE_FLAG = "_late"
"""Set in a skill run's variables (seconds late) when the press that started it was late."""

_KEEP_OUT = {"now", "event", "mode", "mode_name", "feedback", "place", "context", "state", "skill", "_depth",
             LATE_FLAG}


def describe_delay(seconds: float) -> str:
    if seconds < 90:
        return f"{round(seconds)} s"
    if seconds < 90 * 60:
        return f"{round(seconds / 60)} min"
    hours = seconds / 3600
    return f"{hours:.1f} h".replace(".0 h", " h")


def _extras(variables: dict[str, Any]) -> dict[str, Any]:
    """Phrase slots and the like ("set the car to {value}"), so "Run now" runs the same thing."""
    out: dict[str, Any] = {}
    for k, v in variables.items():
        if k in _KEEP_OUT or k.startswith("_"):
            continue
        try:
            json.dumps(v)
        except (TypeError, ValueError):
            continue
        out[k] = v
    return out


def _event(variables: dict[str, Any]) -> dict[str, Any]:
    ev = variables.get("event")
    if not isinstance(ev, dict):
        return {}
    keep = {k: ev.get(k) for k in ("id", "gesture", "sequence", "transcript", "payload")}
    at = ev.get("at")
    keep["at"] = at.isoformat() if isinstance(at, datetime) else at
    return keep


class LatePresses:
    def __init__(self, rt: Runtime) -> None:
        self.rt = rt

    async def _load(self, now: float) -> list[dict[str, Any]]:
        held = await self.rt.store.get(HELD_KEY, [])
        if not isinstance(held, list):
            return []
        return [h for h in held if isinstance(h, dict) and float(h.get("expires", 0)) > now]

    async def hold(self, skill: Skill, variables: dict[str, Any], *, via: str) -> dict[str, Any]:
        """Keep a late press's skill for "Run now" and tell the user what didn't run."""
        now = time.time()
        late = float(variables.get(LATE_FLAG) or 0)
        ev = _event(variables)
        entry = {
            "id": secrets.token_hex(8), "skill": skill.id, "name": f"{skill.icon} {skill.name}", "via": via,
            "late": late, "at": now, "expires": now + HOLD_TTL_SECONDS, "event": ev, "extras": _extras(variables),
        }
        held = [*await self._load(now), entry][-MAX_HELD:]
        await self.rt.store.set(HELD_KEY, held)
        log.warning("late press (%s late): held %s (%s)", describe_delay(late), skill.id, via)
        await self.rt.store.log_event(delivery_id=ev.get("id"), gesture="late",
                                      detail=f"{describe_delay(late)} late: held {skill.id} ({via})", status="held")
        await self._notify([h for h in held if now - float(h["at"]) <= BURST_SECONDS])
        return entry

    async def _notify(self, burst: list[dict[str, Any]]) -> None:
        if not burst:
            return
        lines = [f"• {h['name']} ({describe_delay(float(h['late']))} late)" for h in burst]
        actions: list[dict[str, Any]] = []
        for h in burst[-3:]:   # ntfy shows at most three buttons
            url = self.rt.links.sign(f"/late/{h['id']}/run", ttl_seconds=HOLD_TTL_SECONDS)
            if url:
                label = f"Run {h['name']}"
                actions.append({"action": "http", "label": label if len(label) <= 40 else "Run it",
                                "url": url, "method": "POST", "clear": len(burst) == 1})
        many = len(burst) > 1
        await self.rt.feedback.say(
            "\n".join(lines) + "\nThese presses reached the hub late (the Pebble app was asleep or the ring "
            "was disconnected), so they didn't run." + (" Tap a button to run one now." if actions else ""),
            title=f"🕓 {len(burst)} late presses not run" if many else "🕓 Late press not run",
            level="important", tags=["hourglass"], actions=actions or None,
            sequence_id=f"late-{burst[0]['id']}",   # a burst updates one notification
            click=f"{self.rt.links.public_url}/#/activity" if self.rt.links.public_url else None,
        )

    async def take(self, hold_id: str) -> dict[str, Any] | None:
        """Remove and return a held press (each "Run now" works once)."""
        now = time.time()
        held = await self._load(now)
        found = next((h for h in held if h.get("id") == hold_id), None)
        if found is not None:
            await self.rt.store.set(HELD_KEY, [h for h in held if h is not found])
        return found

    async def run(self, hold_id: str) -> dict[str, Any] | None:
        """Run a held press now, against the current context. None if it expired or already ran."""
        entry = await self.take(hold_id)
        if entry is None:
            return None
        variables = {**await self.rt.base_vars(), **entry.get("extras", {}), "event": entry.get("event", {})}
        await self.rt.run_skill(str(entry["skill"]), variables, via=f"late press, run from the notification "
                                                                    f"({entry.get('via') or 'ring'})")
        await self.rt.store.log_event(delivery_id=(entry.get("event") or {}).get("id"), gesture="late",
                                      detail=f"ran held {entry['skill']}", status="ok")
        return entry

    async def pending(self) -> list[dict[str, Any]]:
        return await self._load(time.time())
