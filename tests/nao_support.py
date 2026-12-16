"""Fake NAOqi eyes and buttons for the device binding tests (vschroeter/Zuruf#489)."""

from __future__ import annotations

from types import SimpleNamespace


class FakeEyes:
    """Records every eye color call: ``("listening", None)`` or ``("fade", 0x555555)``."""

    def __init__(self) -> None:
        self.painted: list[tuple[str, int | None]] = []
        for name in ("idle", "listening", "listening_to_user_speaking", "thinking", "speaking", "off"):
            setattr(self, name, self._recorder(name))

    def _recorder(self, name: str):
        def paint() -> None:
            self.painted.append((name, None))

        return paint

    def fade(self, color, duration: float = 0.15) -> None:
        self.painted.append(("fade", color))

    def names(self) -> list[str]:
        return [name for name, _ in self.painted]


class FakeButton:
    """The ``naoqi_control`` Button's callback lists, driven by ``press`` and ``release``."""

    def __init__(self) -> None:
        self._on_pressed_callbacks: list = []
        self._on_released_callbacks: list = []

    def on_pressed(self, callback) -> None:
        self._on_pressed_callbacks.append(callback)

    def on_released(self, callback) -> None:
        self._on_released_callbacks.append(callback)

    @property
    def subscriptions(self) -> int:
        return len(self._on_pressed_callbacks) + len(self._on_released_callbacks)

    async def press(self) -> None:
        for callback in list(self._on_pressed_callbacks):
            await callback()

    async def release(self) -> None:
        for callback in list(self._on_released_callbacks):
            await callback()

    async def tap(self) -> None:
        await self.press()
        await self.release()


def fake_buttons() -> SimpleNamespace:
    names = ("front_head", "middle_head", "back_head", "left_hand", "right_hand", "left_bumper", "right_bumper")
    return SimpleNamespace(**{name: FakeButton() for name in names})
