# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Darek Margas. See NOTICE.
"""Things that finish in the wrong order: a model request after its call, a
Whisper verdict after its pause, a reply after they carried on, a save after a
delete. And clean-up that must happen whatever fails."""

import asyncio
import dataclasses
import sqlite3
import time
import uuid

import pytest

from phone_agent import calls as calls_mod
from phone_agent import session as session_mod
from phone_agent.calls import CallManager
from phone_agent.db import Database
from phone_agent.dialing import DialRules, normalize_number, number_identity
from phone_agent.dialog import Brief, Turn
from phone_agent.session import SUPERSEDED

from test_approval import BRIEF, manager_for
from test_audit_fixes import make_session
from test_barge_in_and_keys import LONG_LINE, sound_ends
from test_call_flow import FakeAri, FakeDialog, FakeSpeech, make_config

# The prepared first question


class NeverAnswers(FakeDialog):
    def __init__(self):
        super().__init__()
        self.running = self.stopped = False

    async def next_turn(self, *args, **kwargs):
        self.running = True
        try:
            await asyncio.Event().wait()
        finally:
            self.stopped = True


async def test_first_question_is_stopped_with_the_conversation(tmp_path):
    dialog = NeverAnswers()
    session = make_session(tmp_path, dialog=dialog)
    waiting = asyncio.create_task(session._follow_intro())
    await asyncio.sleep(0.05)
    assert dialog.running
    waiting.cancel()  # the watchdog, or the owner hanging up
    await asyncio.gather(waiting, return_exceptions=True)
    assert dialog.stopped


async def test_first_question_is_over_before_their_words_are_answered(tmp_path):
    dialog = NeverAnswers()
    session = make_session(tmp_path, dialog=dialog)
    said = (bytes(16000), None, time.time())
    asyncio.get_running_loop().call_later(0.05, session.utterances.put_nowait, said)
    assert await session._follow_intro() is False
    assert dialog.running and dialog.stopped  # not merely asked to stop
    assert not session.utterances.empty()  # theirs to answer in the main loop


# A verdict that arrives late


class SlowWhisper(FakeSpeech):
    def __init__(self, text: str):
        self.text = text
        self.answer = asyncio.Event()

    async def transcribe(self, pcm: bytes) -> str:
        await self.answer.wait()
        return self.text


async def second_pause_while_the_first_is_judged(tmp_path, text: str):
    speech = SlowWhisper(text)
    session = make_session(tmp_path, speech=speech)
    await session._say("We spoke to your colleague on Tuesday.")
    session._frames.extend(LONG_LINE[i:i + 640] for i in range(0, len(LONG_LINE), 640))
    session._on_speech_start()
    sound_ends(session)  # Whisper starts on the first sound and is slow
    session._paused_at = None  # no verdict in time: the line resumed
    await asyncio.sleep(0.02)
    session._on_speech_start()  # a second sound pauses it again
    second = session._paused_at
    assert second is not None
    speech.answer.set()
    await asyncio.sleep(0.05)
    return session, second


async def test_late_noise_verdict_does_not_resume_a_later_pause(tmp_path):
    session, second = await second_pause_while_the_first_is_judged(tmp_path, "")
    assert session._paused_at == second  # still waiting for its own verdict


async def test_late_words_do_not_cut_a_later_line_but_are_still_filed(tmp_path):
    session, second = await second_pause_while_the_first_is_judged(tmp_path, "Mm, right.")
    assert session._paused_at == second and session._frames
    assert not session.call.transcript[-1][1].endswith("[interrupted]")
    assert await session._heard(session.utterances.get_nowait()) == "Mm, right."
    assert ("callee", "Mm, right.") in session.call.transcript


async def test_an_unjudged_utterance_does_not_settle_a_pause(tmp_path):
    session = make_session(tmp_path)
    session._play(LONG_LINE)
    session._on_speech_start()
    paused = session._paused_at
    # Something said earlier, read only now: it isn't what paused us.
    await session._heard((bytes(16000), None, time.time() - 5))
    assert session._paused_at == paused and session._frames


# They carry on while the first sentence is rendered


class SlowPiper(FakeSpeech):
    def __init__(self):
        self.rendering = asyncio.Event()
        self.rendered = asyncio.Event()

    async def synthesize(self, text: str) -> bytes:
        self.rendering.set()
        await self.rendered.wait()
        return await super().synthesize(text)


class Streams(FakeDialog):
    async def next_turn(self, brief, transcript, answers, event, notes=None, on_sentence=None):
        self.calls += 1
        await on_sentence("Of course, I can hold.")
        return Turn(say="Of course, I can hold.", answers={}, notes="", end_call=False, outcome="in_progress")


async def test_reply_is_dropped_if_they_carry_on_while_it_is_rendered(tmp_path):
    speech = SlowPiper()
    session = make_session(tmp_path, speech=speech, dialog=Streams())
    turn = asyncio.create_task(session._turn_with_filler("They said something.", they_spoke=False))
    await asyncio.wait_for(speech.rendering.wait(), 2)
    assert session._streamed_at and not session._streamed_out  # words arrived, nothing said
    session._on_speech_start()  # "...and another thing"
    speech.rendered.set()
    assert await asyncio.wait_for(turn, 2) is SUPERSEDED
    assert not session._frames and session.call.transcript == []


async def test_reply_that_is_playing_is_paused_not_dropped(tmp_path):
    speech = SlowPiper()
    speech.rendered.set()
    session = make_session(tmp_path, speech=speech, dialog=Streams())
    turn = asyncio.create_task(session._turn_with_filler("They said something.", they_spoke=False))
    while not session._frames:
        await asyncio.sleep(0.01)
    session._on_speech_start()
    assert session._streamed_out and session._paused_at is not None
    assert (await asyncio.wait_for(turn, 2)).say == "Of course, I can hold."
    assert session.call.transcript == [("agent", "Of course, I can hold.")]


# Incoming call whose audio never arrives


class ColdModel(FakeDialog):
    async def warm_up(self, brief=None):
        await asyncio.Event().wait()  # an Ollama model that takes minutes to load


async def test_inbound_slot_comes_back_while_the_model_still_loads(tmp_path, monkeypatch):
    monkeypatch.setattr(calls_mod, "INBOUND_CONNECT_SECONDS", 0.2)
    cfg = make_config(tmp_path)
    manager = CallManager(cfg, Database(cfg.data_dir), FakeSpeech(), ColdModel(), None)
    try:
        call = await manager.register_inbound(str(uuid.uuid4()), "0491570156", "", "screener")
        await asyncio.wait_for(call.done.wait(), 3)
        assert call.status == "failed" and "never connected" in call.error
        again = await manager.register_inbound(str(uuid.uuid4()), "0491570157", "", "screener")
        assert again.status == "ringing"  # not "busy"
    finally:
        for task in list(manager._tasks):
            task.cancel()
        await asyncio.gather(*manager._tasks, return_exceptions=True)


# A database that stops taking writes


class FullDisk(Database):
    failing = lambda self, row: False  # noqa: E731

    def save_call(self, call):
        if self.failing(call):
            raise sqlite3.OperationalError("database or disk is full")
        super().save_call(call)


async def a_call(manager, db):
    """One whole outbound call against a fake Asterisk."""
    import phone_agent.vad as vad
    server = await asyncio.start_server(manager.handle_audiosocket, "127.0.0.1", 0)
    manager.ari = FakeAri(server.sockets[0].getsockname()[1])
    orig = vad.webrtcvad.Vad.is_speech
    vad.webrtcvad.Vad.is_speech = lambda self, frame, rate: max(frame) > 8
    try:
        call = manager.start_call("+61 8 5550 1234", BRIEF)
        await asyncio.wait_for(call.done.wait(), 30)
        await asyncio.wait_for(manager.ari.task, 10)
    finally:
        vad.webrtcvad.Vad.is_speech = orig
        server.close()
    return call


async def test_a_save_failing_mid_call_still_ends_the_call_and_frees_the_line(tmp_path):
    cfg = make_config(tmp_path)
    db = FullDisk(cfg.data_dir)
    db.failing = lambda row: row["status"] == "connected"
    manager = CallManager(cfg, db, FakeSpeech(), FakeDialog(), None)
    call = await a_call(manager, db)
    assert call.status == "finished" and call.outcome == "completed"
    assert db.get_call(call.id)["status"] == "finished"  # the last save went through
    assert call.id not in manager.calls and not manager._slots.locked()


async def test_a_call_that_could_not_be_saved_stays_readable(tmp_path):
    cfg = make_config(tmp_path)
    db = FullDisk(cfg.data_dir)
    db.failing = lambda row: row["status"] != "queued"
    manager = CallManager(cfg, db, FakeSpeech(), FakeDialog(), None)
    call = await a_call(manager, db)
    assert call.unsaved and not manager._slots.locked()
    assert manager.get(call.id)["answers"] == {"price": "two hundred dollars"}  # from memory
    assert db.get_call(call.id)["status"] == "queued"


async def test_no_call_is_placed_when_it_cannot_be_saved(tmp_path):
    cfg = make_config(tmp_path)
    db = FullDisk(cfg.data_dir)
    db.failing = lambda row: True
    manager = CallManager(cfg, db, FakeSpeech(), FakeDialog(), None)
    with pytest.raises(RuntimeError, match="can't save"):
        manager.start_call("+61 8 5550 1234", BRIEF)
    assert not manager.calls and not manager._tasks


# Deleting a call that is still being wrapped up


async def test_deleted_call_does_not_come_back(tmp_path):
    manager, ari = manager_for(tmp_path)
    hung_up = asyncio.Event()

    async def slow_hangup(channel_id):
        await hung_up.wait()

    ari.hangup = slow_hangup
    call = manager.start_call("02 5550 0000", BRIEF)
    while call.status != "not_answered":
        await asyncio.sleep(0.05)
    assert not manager.delete(call.id)  # in a final status, but not wrapped up
    hung_up.set()
    await asyncio.wait_for(call.done.wait(), 5)
    assert manager.delete(call.id)
    await asyncio.sleep(0.05)
    assert manager.db.get_call(call.id) is None


# One identity per destination


def test_blocked_number_is_blocked_without_its_area_code():
    rules = DialRules(local_area_code="02", block_pattern="0255501234")
    for typed in ("02 5550 1234", "+61 2 5550 1234", "5550 1234"):
        with pytest.raises(ValueError):
            normalize_number(typed, rules)
    assert normalize_number("5550 1235", rules) == "55501235"  # still dialled as typed
    with pytest.raises(ValueError):
        normalize_number("5550 1234", DialRules(local_area_code="02", block_pattern=r"\+?612555.*"))


def test_number_identity():
    sydney = DialRules(local_area_code="02")
    assert number_identity("5550 1234", sydney) == number_identity("(02) 5550 1234", sydney) == "0255501234"
    assert number_identity("5550 1234", dataclasses.replace(sydney, dial_format="e164")) == "+61255501234"
    assert number_identity("7999", sydney) == "7999"
    assert number_identity("0491 570 156", sydney) == normalize_number("0491 570 156", sydney)


def test_an_approval_covers_the_number_however_it_is_typed(tmp_path):
    rules = DialRules(local_area_code="02")
    manager, _ = manager_for(tmp_path, call_approval="new_numbers", approval_token="a", dial_rules=rules,
                             approved_numbers=["02 5550 3333"])
    assert manager.auto_approval("5550 0000") is None
    manager.db.approve_number("0255500000", "")
    assert manager.auto_approval("5550 0000") == manager.auto_approval("02 5550 0000") == "number approved before"
    assert manager.auto_approval("5550 3333") == "in APPROVED_NUMBERS"
    manager.db.approve_number("55501111", "")  # remembered by an earlier version, as dialled
    assert manager.auto_approval("5550 1111") == "number approved before"


async def test_approving_a_local_number_remembers_the_full_one(tmp_path):
    manager, _ = manager_for(tmp_path, call_approval="new_numbers", approval_token="a",
                             dial_rules=DialRules(local_area_code="02"))
    call = manager.start_call("5550 2222", BRIEF)
    assert call.status == "awaiting_approval"
    assert manager.approve(call.id, remember=True)
    assert manager.db.number_approved("0255502222")
    for task in list(manager._tasks):
        task.cancel()
    await asyncio.gather(*manager._tasks, return_exceptions=True)
