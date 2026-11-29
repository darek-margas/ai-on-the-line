# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Darek Margas. See NOTICE.
"""STT_KEEP_WARM_SECONDS: a shared Whisper is pinged while no call is on."""

import asyncio
import logging
import uuid

import pytest

from phone_agent import calls as calls_mod
from phone_agent import config as config_mod
from phone_agent.calls import CallManager, CallState
from phone_agent.db import Database

from test_approval import BRIEF
from test_call_flow import FakeDialog, FakeSpeech, make_config


class Whisper(FakeSpeech):
    def __init__(self, seconds: float = 0.0, down: bool = False):
        self.seconds, self.down, self.heard = seconds, down, []

    async def transcribe(self, pcm: bytes) -> str:
        self.heard.append(len(pcm))
        await asyncio.sleep(self.seconds)
        if self.down:
            raise ConnectionError("whisper is restarting")
        return ""


async def pinging(tmp_path, speech, live: str | None = None, seconds: float = 0.25):
    cfg = make_config(tmp_path)
    manager = CallManager(cfg, Database(cfg.data_dir), speech, FakeDialog(), None)
    if live:
        call = CallState(id=str(uuid.uuid4()), phone="0255501234", brief=BRIEF, owner="Alex", db=manager.db)
        call.status = live
        manager.calls[call.id] = call
    task = asyncio.create_task(manager.keep_stt_warm(0.05))
    await asyncio.sleep(seconds)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def test_whisper_is_pinged_at_once_and_then_regularly(tmp_path, caplog):
    speech = Whisper()
    with caplog.at_level(logging.WARNING, logger="phone_agent.calls"):
        await pinging(tmp_path, speech)
    assert len(speech.heard) >= 3 and set(speech.heard) == {16000}  # half a second of silence each
    assert not caplog.records  # warm: nothing worth a line in the log


@pytest.mark.parametrize("status", ["dialing", "ringing", "connected"])
async def test_no_ping_while_a_call_is_on(tmp_path, status):
    speech = Whisper()
    await pinging(tmp_path, speech, live=status)
    assert speech.heard == []


async def test_a_finished_call_does_not_stop_the_pings(tmp_path):
    speech = Whisper()
    await pinging(tmp_path, speech, live="finished")
    assert speech.heard


async def test_a_cold_whisper_is_logged(tmp_path, caplog, monkeypatch):
    monkeypatch.setattr(calls_mod, "COLD_STT_SECONDS", 0.02)
    with caplog.at_level(logging.WARNING, logger="phone_agent.calls"):
        await pinging(tmp_path, Whisper(seconds=0.05))
    assert any("gone cold" in r.getMessage() for r in caplog.records)


async def test_pings_go_on_after_whisper_fails(tmp_path, caplog):
    speech = Whisper(down=True)
    with caplog.at_level(logging.WARNING, logger="phone_agent.calls"):
        await pinging(tmp_path, speech)
    assert len(speech.heard) >= 2
    assert any("didn't answer" in r.getMessage() for r in caplog.records)


def test_keep_warm_setting():
    assert config_mod._keep_warm("0") == 0 and config_mod._keep_warm("") == 0
    assert config_mod._keep_warm("600") == 600
    assert config_mod._keep_warm("5") == 30  # not a load test
    with pytest.raises(SystemExit):
        config_mod._keep_warm("-1")
