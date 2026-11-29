# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Darek Margas. See NOTICE.
"""Hold music with no gap in it: the VAD never sees a pause, so it reads as one
endless sentence. The conversation must not wait for that sentence to end."""

import asyncio
import time

from phone_agent.dialog import Turn
from phone_agent.session import HANGUP, UNBROKEN_CUTS, runs_on

from test_audit_fixes import make_session
from test_call_flow import FakeDialog, FakeSpeech

LYRICS = ("And I will always think of you when the evening comes around and the lights are low "
          "and the river runs down to the sea and the wind is calling out my name again tonight")


class Sings(FakeSpeech):
    def __init__(self, text: str):
        self.text = text

    async def transcribe(self, pcm: bytes) -> str:
        return self.text


class Quiet(FakeDialog):
    async def next_turn(self, brief, transcript, answers, event, notes=None, on_sentence=None):
        self.calls += 1
        return Turn(say="", answers={}, notes="", end_call=False, outcome="in_progress")


def test_what_counts_as_running_on():
    assert not runs_on(["I was going to say that the"], 0)  # a person, mid-sentence: wait
    assert not runs_on(["Yes, so what happened was"], 1)  # one long stretch can be a long answer
    assert runs_on(["Yes, so what happened was", LYRICS], UNBROKEN_CUTS)
    assert runs_on(["Thank you."], 0) and runs_on(["Beep.", ""], 0)  # only hold noise so far
    assert not runs_on(["That's all fine.", "Thank you."], 0)  # a person who then carries on
    assert not runs_on([""], 0) and runs_on(["", ""], UNBROKEN_CUTS)


def answered_into_sound(tmp_path, text: str):
    """A session past the first words, where sound never pauses: every utterance
    is one the VAD had to cut, and another is already under way."""
    session = make_session(tmp_path, speech=Sings(text), dialog=Quiet())
    session.segmenter.max_bytes = 16000
    session.segmenter._in_speech = True

    async def nothing(*args, **kwargs):
        return None

    session._first_words = session._say = session._follow_intro = nothing
    return session


async def unbroken_music(tmp_path, text: str):
    session = answered_into_sound(tmp_path, text)
    session.max_hold_seconds = 1
    session._on_hold = True

    async def music():
        while True:
            session.utterances.put_nowait((bytes(16000), None, time.time()))
            await asyncio.sleep(0.05)

    playing = asyncio.create_task(music())
    try:
        await asyncio.wait_for(session._converse(), 8)
    finally:
        playing.cancel()
    return session


async def test_music_with_lyrics_still_runs_into_the_hold_limit(tmp_path):
    session = await unbroken_music(tmp_path, LYRICS)
    assert session.call.outcome == "time_limit"
    assert any("on hold" in note for note in session.call.notes)


async def test_music_whisper_hears_nothing_in_is_noted_as_hold(tmp_path):
    session = answered_into_sound(tmp_path, "")
    for _ in range(UNBROKEN_CUTS):
        session.utterances.put_nowait((bytes(16000), None, time.time()))
    asyncio.get_running_loop().call_later(0.5, session.utterances.put_nowait, HANGUP)
    await asyncio.wait_for(session._converse(), 8)
    assert session._on_hold_flag  # the wait from here on isn't charged as conversation
