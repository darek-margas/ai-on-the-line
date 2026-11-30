# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Darek Margas. See NOTICE.
"""Real calls from 30 November 2026, replayed: what the other end said, in the
order and rhythm it came, with the model's choices scripted. Each of these went
wrong on the day because a rule in the conversation loop overruled a correct
choice by the model."""

import asyncio
import time
import uuid

from phone_agent.calls import CallState
from phone_agent.db import Database
from phone_agent.dialog import Brief, Turn
from phone_agent import session as session_mod
from phone_agent.session import CallSession

from test_call_flow import FakeDialog, FakeSpeech

OPENING = "Hi, I'm Alex's assistant, calling on his behalf about powered sites for a motorhome. Could I ask a few quick questions?"
BRIEF = Brief(goal="g", callee="Holiday park", opening_line=OPENING, questions={"sites": "sites?"})


class Heard(FakeSpeech):
    """Whisper: returns the lines of the call in order."""

    def __init__(self):
        self.lines: list[str] = []

    async def transcribe(self, pcm: bytes) -> str:
        return self.lines.pop(0)


class Model(FakeDialog):
    """The in-call model: `choose` gets the transcript and returns (say, dtmf)."""

    def __init__(self, choose, seconds: float = 0.0):
        super().__init__()
        self.choose, self.seconds, self.saw = choose, seconds, []

    async def next_turn(self, brief, transcript, answers, event, notes=None, on_sentence=None):
        self.calls += 1
        last = next((text for who, text in reversed(transcript) if who == "callee"), "")
        self.saw.append(last)
        await asyncio.sleep(self.seconds)
        say, dtmf = self.choose(transcript)
        return Turn(say=say, dtmf=dtmf, answers={}, notes="", end_call=False, outcome="in_progress")


class Replay:
    def __init__(self, tmp_path, choose, model_seconds: float = 0.0):
        call = CallState(id=str(uuid.uuid4()), phone="0255501234", brief=BRIEF, owner="Alex",
                         db=Database(str(tmp_path)))
        call.started = time.time()
        self.speech, self.model, self.pressed = Heard(), Model(choose, model_seconds), []
        self.session = CallSession(call, None, None, self.speech, self.model, max_call_seconds=60,
                                   hold_timeout_seconds=30, barge_in=True, send_dtmf=self._press)

    async def _press(self, digits: str) -> None:
        self.pressed.append(digits)

    async def _play_out(self) -> None:
        # Stands in for the send loop: whatever we say is "played" at once.
        while True:
            self.session._frames.clear()
            self.session._drained.set()
            await asyncio.sleep(0.01)

    async def _far_end(self, lines) -> None:
        for gap, text, seconds in lines:
            await asyncio.sleep(gap)
            self.session._on_speech_start()  # the VAD hears them begin
            await asyncio.sleep(0.05)
            # Several texts: utterances that were waiting together when we got to them.
            for part in [text] if isinstance(text, str) else text:
                self.speech.lines.append(part)
                self.session.utterances.put_nowait((bytes(int(seconds * 2 * self.session.rate)), None, time.time()))

    async def run(self, lines, then: float = 0.6) -> list[tuple[str, str]]:
        """Play the far end's lines as (gap before, text, how long it lasted), then
        listen for `then` seconds more. Returns the transcript."""
        tasks = [asyncio.create_task(t) for t in (self.session._converse(), self._play_out())]
        await self._far_end(lines)
        await asyncio.sleep(then)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        return self.session.call.transcript

    def spoken(self) -> list[str]:
        return [text for who, text in self.session.call.transcript if who == "agent" and not text.startswith("[pressed")]


RAC_MENU = ("Thank you for calling RAC Esperance Holiday Park. If you wish to check availability or make a new "
            "booking, please press 1. For existing bookings or any other inquiries, press 2.")
RAC_ADVERT = "Want to save time? You can make your booking online by visiting our website."


def press_once(key: str):
    def choose(transcript) -> tuple[str, str]:
        pressed = any(text.startswith("[pressed") for who, text in transcript if who == "agent")
        return ("", "") if pressed else ("", key)
    return choose


async def test_key_press_survives_an_advert_after_the_menu(tmp_path):
    """RAC Esperance: the model pressed 1, the advert that followed the menu had no
    "press" in it, so the key was dropped and our opening line said to a recording.
    The line went dead after 42 seconds, twice."""
    replay = Replay(tmp_path, press_once("1"), model_seconds=0.5)  # the advert starts before the model answers
    await replay.run([(0.1, RAC_MENU, 11.0), (0.3, RAC_ADVERT, 6.0)])
    assert replay.pressed == ["1"]
    assert replay.spoken() == []


JUCY = [
    "Good day adventurer, you've reached Jucy. Let's greenlight your adventure and get this road trip rolling.",
    "Just so you know, this call may be recorded for training and quality purposes, so let's make it fun.",
    "On the road living your best Jucy life and need a hand? Press 1.",
    "Ready to plan your next adventure and lock in a booking? Press 2.",
    "Need to tweak an existing booking. Press 3.",
]


def wants_bookings(transcript) -> tuple[str, str]:
    heard = " ".join(text for who, text in transcript if who == "callee")
    pressed = any(text.startswith("[pressed") for who, text in transcript if who == "agent")
    return ("", "2") if "Press 2" in heard and not pressed else ("", "")


async def test_menu_options_arriving_one_by_one_do_not_cancel_the_key_press(tmp_path):
    """Jucy / Star RV: each option was its own utterance and the menu looped a second
    after the last one. Every new line cancelled the reply being prepared, so the
    menu played three times before a key went out."""
    replay = Replay(tmp_path, wants_bookings, model_seconds=0.3)
    one_pass = [(0.15, line, 6.0) for line in JUCY]
    await replay.run(one_pass + one_pass[:2], then=0.2)
    assert replay.pressed == ["2"]  # during the first pass, not the third
    assert replay.spoken() == []


def talks_to_sandra(transcript) -> tuple[str, str]:
    callee = [text for who, text in transcript if who == "callee"]
    said = [text for who, text in transcript if who == "agent"]
    if "press 2" in callee[-1] and not said:
        return "", "2"
    if "Sandra" in callee[-1]:
        return f"Hi Sandra, {OPENING[4:]}", ""
    if callee[-1] in ("Yeah.", "Hello?") and any("Sandra" in s for s in said):
        return "Great, thanks Sandra! Could they get a powered site in late January?", ""
    return "", ""


async def test_yes_to_may_i_ask_is_an_answer_and_the_intro_is_not_repeated(tmp_path, monkeypatch):
    """Tasman Albany: Sandra said "Yeah." to "Could I ask a few quick questions?" and
    it was dropped as "go ahead, I'm listening". Then her "Hello?" was taken for
    someone picking up out of a queue, and she got the whole introduction again."""
    monkeypatch.setattr(session_mod, "STALE_HELLO_SECONDS", 0.0)  # her "Hello?" came six seconds later
    replay = Replay(tmp_path, talks_to_sandra, model_seconds=0.05)
    transcript = await replay.run([
        (0.1, "Thank you for calling Tasman Holiday Parks, Albany. To speak about an existing booking, press 1. "
              "To speak about a new booking, press 2. Or for anything else, please press 3.", 15.0),
        # The hold message and Sandra's greeting were taken in together, so the model
        # answered her, with her name in its introduction.
        (0.4, ("We appreciate your patience. Please stay on the line. If you want to jump the queue, did you know "
               "you can research and book any of our parks online?",
               "Good morning Tasman Holiday Parks Albany, this is Sandra, how can I help you?"), 5.0),
        (0.5, "Yeah.", 0.5),
        (0.5, "Hello?", 0.5),
    ])
    assert replay.pressed == ["2"]
    said = replay.spoken()
    assert sum("assistant" in line for line in said) == 1, transcript  # introduced once
    assert said[1].startswith("Great, thanks Sandra!"), transcript  # straight after her "Yeah."
    assert replay.model.saw.count("Yeah.") == 1 and replay.model.saw[-1] == "Hello?"  # hers to answer, not a rule's


def test_an_introduction_with_their_name_in_it_still_counts(tmp_path):
    session = Replay(tmp_path, lambda transcript: ("", "")).session
    assert not session._introduced()
    session.call.add_transcript("agent", "[pressed 2]")
    assert not session._introduced()
    session.call.add_transcript("agent", "Hi Sandra, I'm Alex's assistant, calling on his behalf about powered sites.")
    assert session._introduced()


def test_what_counts_as_a_menu_still_waiting_for_a_key(tmp_path):
    session = Replay(tmp_path, lambda transcript: ("", "")).session
    said = session.call.add_transcript
    said("callee", RAC_MENU)
    said("callee", RAC_ADVERT)
    assert session._menu_playing()  # the advert doesn't end it
    said("agent", "[pressed 1]")
    assert not session._menu_playing()  # we've chosen
    said("callee", "For powered sites, press 1. For cabins, press 2.")
    assert session._menu_playing()  # a second menu
    said("callee", "Reservations, Sam speaking.")
    assert not session._menu_playing()  # never press keys at a person
