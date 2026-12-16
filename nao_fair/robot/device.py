"""The NAO as the Zuruf session's device: the bridge microphone and NAOqi speech.

This is the minimal device of vschroeter/Zuruf#486: it hears through the link's
microphone bridge and speaks each answer sentence with the robot's own TTS. Seams:

- C2 (#489): eyes/LEDs from ``show_display_state``, head buttons and their bindings
  (today ``LiveLink`` still binds the buttons and ``Runtime`` maps them to actions).
- C3 (#490): native sentence delivery with bounded cancellation, pronunciation and
  per-device volume/speed/language; ``speak`` calls ``LiveLink.say_answer`` once per
  sentence until then.
- C4 (#491): gestures as ``@action`` methods of this class.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from zuruf import AnswerStream, AudioSource, ZurufDevice

if TYPE_CHECKING:
    from nao_fair.robot.live import LiveLink


class Nao(ZurufDevice):
    """One connected robot; opened in at most one session at a time."""

    def __init__(self, link: LiveLink) -> None:
        self.link = link

    def microphone(self) -> AudioSource:
        return self.link.microphone

    async def speak(self, answer: AnswerStream) -> None:
        # Fetching the next sentence confirms the previous one as spoken; a
        # cancellation (interrupt, close) stops the robot's speech in say_answer.
        async for sentence in answer.sentences():
            await self.link.say_answer(sentence.spoken_text or sentence.text)

    async def start(self) -> None:
        await self.link.attach_device(self)

    async def stop(self) -> None:
        self.link.detach_device(self)

    async def pause_input(self, reason: str = "") -> None:
        """Microphone or speech recognition switched off (vschroeter/Zuruf#487).

        Zuruf stops reading the bridge (its socket closes, no loss); the robot still
        speaks answers, phrases and spoken feedback.
        """
        await super().pause_input(reason)
        self.link.note_input_paused(True)

    async def resume_input(self) -> None:
        await super().resume_input()
        self.link.note_input_paused(False)
