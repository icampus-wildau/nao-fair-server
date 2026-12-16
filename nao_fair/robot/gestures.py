"""The four robot gestures as committed device actions (vschroeter/Zuruf#491, C4).

``Gestures`` is a mixin of ``Nao``: Zuruf binds its ``@action`` methods to each device
instance. An action starts only after the turn's commit (a gesture that comes before any
text waits at most ``[session] join_seconds``, 0.6 s by default, so a draft that the
visitor's next words replace moves nothing). Its result does not go back to the model, so
a gesture costs no model round, and a failing gesture is only logged.

The motion itself stays with ``naoqi_control``'s ``Motion`` of the link's controller, the
same path as ``LiveLink.execute_motion`` and the speech motions: a second play on an arm
or the head that is already moving is ignored there, ``Motion.cancel`` ends a gesture, and
a closing link plays nothing. A gesture never speaks, retries after a reconnect or asks the
model again. The descriptions are German like the booth tools they replace; the voice
conversation and the model prompt are German.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BeforeValidator
from zuruf import ToolError, action

Side = Literal["left", "right", "both"]
SIDES: dict[str, tuple[str, ...]] = {
    "left": ("left",),
    "right": ("right",),
    "both": ("left", "right"),
}
"""The robot's own left and right; ``both`` plays the left arm and the right arm."""


def _normalize_side(value: Any) -> Any:
    return value.strip().lower() if isinstance(value, str) else value


GestureSide = Annotated[Side, BeforeValidator(_normalize_side)]


class Gestures:
    """``wave``, ``farewell``, ``nod`` and ``shake`` for a device that has a ``link``."""

    def _motion(self) -> Any:
        """The controller's ``Motion``, or ``ToolError`` while the robot cannot move."""
        link = self.link  # type: ignore[attr-defined]
        nao = getattr(link, "nao", None)
        if (
            nao is None
            or getattr(self, "_stopped", False)
            or not getattr(self, "available", True)
            or getattr(link, "_closing", False)
        ):
            raise ToolError("Der Roboter ist nicht erreichbar.")
        return nao.motion

    @action(
        "Ausladendes Winken zum Grüßen. Rufe dieses Werkzeug auf, wenn der Nutzer dich "
        "bittet zu winken oder zu grüßen. Zum Verabschieden nutze farewell. Der Roboter "
        "sitzt; es bewegen sich nur die Arme. left ist die linke Hand des Roboters, right "
        "die rechte, both beide Hände. Nutze left, wenn keine Seite genannt wird."
    )
    async def wave(self, side: GestureSide = "left") -> dict:
        """Which hand waves: left, right or both."""
        await self._motion().wave_and_wait(SIDES[side])
        return {"ok": True, "waving": list(SIDES[side])}

    @action(
        "Kurzes Verabschieden mit einer kleinen Armbewegung, ohne das ausladende Winken. "
        "Rufe dieses Werkzeug auf, wenn der Nutzer sich verabschiedet oder gehen möchte. "
        "Zum Grüßen oder wenn ausdrücklich gewinkt werden soll, nutze wave. left ist die "
        "linke Hand, right die rechte, both beide. Nutze left, wenn keine Seite genannt wird."
    )
    async def farewell(self, side: GestureSide = "left") -> dict:
        """Which hand says goodbye: left, right or both."""
        await self._motion().farewell_and_wait(SIDES[side])
        return {"ok": True, "farewell": list(SIDES[side])}

    @action(
        "Kleines Nicken mit dem Kopf. Rufe dieses Werkzeug auf, wenn du einer Aussage "
        "zustimmst oder etwas bejahst, also bei Zustimmung und bei Ja. Nicht bei Ablehnung "
        "oder Nein; dafür nutze shake."
    )
    async def nod(self) -> dict:
        await self._motion().nod_and_wait()
        return {"ok": True, "gesture": "nod"}

    @action(
        "Kleines Kopfschütteln. Rufe dieses Werkzeug auf, wenn du etwas ablehnst oder "
        "verneinst, also bei Ablehnung und bei Nein. Nicht bei Zustimmung oder Ja; dafür "
        "nutze nod."
    )
    async def shake(self) -> dict:
        await self._motion().shake_and_wait()
        return {"ok": True, "gesture": "shake"}
