# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Darek Margas. See NOTICE.
"""A sound over our line is judged wherever the conversation is busy, keys are
never pressed twice, and a form posted from another site is refused."""

import asyncio
import logging
import time

import httpx
import pytest
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from phone_agent import ami as ami_mod
from phone_agent import audiosocket as ass
from phone_agent import calls as calls_mod
from phone_agent import dtmf
from phone_agent import session as session_mod
from phone_agent.ami import Ami, DtmfFailed
from phone_agent.auth import COOKIE, TokenAuth

from test_audit_fixes import OPENING, make_session
from test_call_flow import FakeSpeech
from test_turn_order import PreparedQuestion

LONG_LINE = bytes(640) * 50  # one second of our speech


class Hears(FakeSpeech):
    def __init__(self, text: str):
        self.text = text
        self.transcribed = 0

    async def transcribe(self, pcm: bytes) -> str:
        self.transcribed += 1
        return self.text


class Writer:
    def write(self, data):
        pass

    async def drain(self):
        pass


def sound_ends(session, pcm: bytes = bytes(16000)) -> None:
    """The VAD reports the end of whatever paused us."""
    session.segmenter.push = lambda _: [("end", pcm)]
    session._feed_vad(b"")


# A sound over our line


async def test_noise_resumes_the_line_while_nobody_reads_utterances(tmp_path):
    session = make_session(tmp_path, speech=Hears(""))
    session._play(LONG_LINE)
    session._on_speech_start()
    assert session._paused_at is not None
    sound_ends(session)
    await asyncio.sleep(0.05)  # nobody called _heard: the introduction is still playing out
    assert session._paused_at is None and session._frames  # resumed, nothing dropped
    assert not session._judging


async def test_words_drop_the_line_and_are_filed_once(tmp_path):
    speech = Hears("Hang on, who is this?")
    session = make_session(tmp_path, speech=speech)
    await session._say(OPENING)
    session._frames.extend(ass.split_frames(LONG_LINE, session.rate))
    session._on_speech_start()
    sound_ends(session)
    await asyncio.sleep(0.05)
    assert not session._frames and session.call.transcript[-1][1].endswith("[interrupted]")
    assert [who for who, _ in session.call.transcript] == ["agent"]  # filed when it's read, not before
    assert await session._heard(session.utterances.get_nowait()) == "Hang on, who is this?"
    assert [who for who, _ in session.call.transcript].count("callee") == 1
    assert speech.transcribed == 1  # Whisper heard it once


async def test_a_sound_that_ended_is_not_cut_by_the_timer(tmp_path):
    session = make_session(tmp_path)
    session.writer = Writer()
    session._play(LONG_LINE)
    session._paused_at = time.monotonic() - 2  # paused two seconds ago; the sound is over
    sending = asyncio.create_task(session._send_loop())
    await asyncio.sleep(0.1)
    assert session._frames and session._paused_at is not None  # waiting for the verdict
    session.segmenter._in_speech = True  # they are in fact still talking
    await asyncio.sleep(0.1)
    assert not session._frames  # now it's an interruption
    sending.cancel()


async def test_no_verdict_resumes_the_line(tmp_path):
    session = make_session(tmp_path)
    session.writer = Writer()
    session._play(LONG_LINE)
    frames = len(session._frames)
    session._paused_at = time.monotonic() - session_mod.BARGE_IN_GIVE_UP_SECONDS - 1
    sending = asyncio.create_task(session._send_loop())
    await asyncio.sleep(0.1)
    assert session._paused_at is None and 0 < len(session._frames) < frames  # playing again
    sending.cancel()


def judged(text: str):
    verdict = asyncio.get_running_loop().create_future()
    verdict.set_result(text)
    return bytes(6400), None, time.time(), verdict


async def test_a_cough_over_the_introduction_does_not_cancel_the_first_question(tmp_path, monkeypatch):
    monkeypatch.setattr(session_mod, "INTRO_PAUSE_SECONDS", 0.2)
    session = make_session(tmp_path, dialog=PreparedQuestion())
    said = []

    async def say(text, *args, **kwargs):
        said.append(text)

    session._say = say
    session.utterances.put_nowait(judged(""))
    assert await session._follow_intro() is False
    assert said == ["Are you selling real trees this year?"]
    assert session.utterances.empty()


async def test_words_over_the_introduction_go_to_the_conversation(tmp_path, monkeypatch):
    monkeypatch.setattr(session_mod, "INTRO_PAUSE_SECONDS", 0.2)
    session = make_session(tmp_path, dialog=PreparedQuestion())
    said = []

    async def say(text, *args, **kwargs):
        said.append(text)

    session._say = say
    session.utterances.put_nowait(judged("Sorry, who?"))
    assert await session._follow_intro() is False
    assert said == [] and session.utterances.qsize() == 1


# Keys


async def pressed_before_failing(monkeypatch, error: Exception) -> int:
    monkeypatch.setattr(ami_mod, "DIGIT_MS", 0)
    monkeypatch.setattr(ami_mod, "GAP_SECONDS", 0)
    ami = Ami("http://pbx.invalid/rawman", "u", "p")
    sent = []

    async def action(**fields):
        if len(sent) == 2:
            raise error
        sent.append(fields["digit"])

    ami._action = action
    try:
        await ami.play_dtmf("PJSIP/x", "12345")
    except DtmfFailed as failed:
        return failed.sent
    raise AssertionError("it should have failed")


async def test_a_refused_key_is_not_counted_as_pressed(monkeypatch):
    assert await pressed_before_failing(monkeypatch, RuntimeError("AMI PlayDTMF failed")) == 2
    assert await pressed_before_failing(monkeypatch, httpx.ConnectError("no route")) == 2


async def test_a_key_with_a_lost_answer_counts_as_pressed(monkeypatch):
    assert await pressed_before_failing(monkeypatch, httpx.ReadTimeout("slow")) == 3


async def test_only_the_keys_that_did_not_go_out_are_played_as_tones(tmp_path):
    session = make_session(tmp_path)

    async def send(digits):
        raise DtmfFailed(2, RuntimeError("AMI went away"))

    session.send_dtmf = send
    await session._press("12345")
    rest = ass.split_frames(dtmf.tones("345", session.rate), session.rate)
    assert list(session._frames) == rest

    async def send_all_but_fail(digits):
        raise DtmfFailed(len(digits), httpx.ReadTimeout("slow"))

    session._frames.clear()
    session.send_dtmf = send_all_but_fail
    await session._press("7")
    assert not session._frames  # the key may have gone out: not pressed again


async def test_any_other_failure_still_plays_every_key_as_tones(tmp_path):
    session = make_session(tmp_path)

    async def send(digits):
        raise ConnectionError("no channel name")

    session.send_dtmf = send
    await session._press("12")
    assert list(session._frames) == ass.split_frames(dtmf.tones("12", session.rate), session.rate)


# Forms posted from another site

TOKEN = "s3cret-token"


def signed_in() -> TestClient:
    inner = Starlette(routes=[Route("/{path:path}", lambda r: PlainTextResponse("ok"), methods=["GET", "POST"])])
    client = TestClient(TokenAuth(inner, TOKEN), follow_redirects=False)
    client.cookies.set(COOKIE, TOKEN)
    return client


def test_a_form_posted_from_another_origin_is_refused():
    c = signed_in()
    assert c.post("/calls/abc/approve", headers={"Origin": "http://testserver"}).text == "ok"
    for origin in ("http://testserver:8123", "https://evil.example", "null"):
        r = c.post("/calls/abc/approve", headers={"Origin": origin})
        assert r.status_code == 403, origin
    assert c.get("/calls/abc", headers={"Origin": "https://evil.example"}).text == "ok"  # reading is not acting


def test_the_browsers_own_verdict_wins_over_the_host_header():
    c = signed_in()
    # Behind a proxy that rewrites Host, the Origin never matches; the browser still says same-origin.
    behind_proxy = {"Origin": "https://calls.example", "Sec-Fetch-Site": "same-origin"}
    assert c.post("/calls/abc/approve", headers=behind_proxy).text == "ok"
    forwarded = {"Origin": "https://calls.example", "X-Forwarded-Host": "calls.example"}
    assert c.post("/calls/abc/approve", headers=forwarded).text == "ok"
    for verdict in ("cross-site", "same-site"):
        r = c.post("/calls/abc/approve", headers={"Origin": "http://testserver", "Sec-Fetch-Site": verdict})
        assert r.status_code == 403, verdict


def test_clients_that_are_not_browsers_are_unaffected():
    c = signed_in()
    assert c.post("/calls/abc/approve").text == "ok"  # curl with the cookie: no Origin
    inner = Starlette(routes=[Route("/{path:path}", lambda r: PlainTextResponse("ok"), methods=["POST"])])
    api = TestClient(TokenAuth(inner, TOKEN))
    headers = {"Authorization": f"Bearer {TOKEN}", "Origin": "https://claude.ai"}
    assert api.post("/mcp", headers=headers).text == "ok"  # a token in a header can't be sent by a stray page


# Disk


def test_a_slow_save_is_logged(tmp_path, monkeypatch, caplog):
    session = make_session(tmp_path)
    monkeypatch.setattr(calls_mod, "SLOW_SAVE_SECONDS", -1)
    with caplog.at_level(logging.WARNING, logger="phone_agent.calls"):
        session.call.changed()
    assert "saving took" in caplog.text


async def test_a_timeout_while_logging_in_is_not_a_key_pressed(monkeypatch):
    monkeypatch.setattr(ami_mod, "DIGIT_MS", 0)
    monkeypatch.setattr(ami_mod, "GAP_SECONDS", 0)
    ami = Ami("http://pbx.invalid/rawman", "u", "p")

    async def post(**fields):
        raise httpx.ReadTimeout("slow")  # the Login never came back: PlayDTMF was never sent

    ami._post = post
    with pytest.raises(DtmfFailed) as failed:
        await ami.play_dtmf("PJSIP/x", "12")
    assert failed.value.sent == 0
