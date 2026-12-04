# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Darek Margas. See NOTICE.
"""What a second MCP client asked for: a pending view, cancelling, retries,
approval in every result, where answers came from, a status read, annotations."""

import asyncio
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from phone_agent.calls import CallState, retry_stop
from phone_agent.db import Database
from phone_agent.dialog import Brief
from phone_agent.server import build_app
from test_approval import BRIEF, manager_for


def tool(mcp, name):
    return mcp._tool_manager.get_tool(name).fn


def app(tmp_path, **changes):
    manager, ari = manager_for(tmp_path, **{"call_approval": "new_numbers", "approval_token": "a", **changes})
    return manager, ari, build_app(manager.cfg, manager, manager.db, None, None, None)


QUESTIONS = [{"name": "q", "description": "q?"}]


async def place(mcp, phone, **more):
    from phone_agent.server import Question
    return await tool(mcp, "place_call")(phone=phone, callee="Motel", goal="g", opening_line="Hi, assistant here",
                                         questions=[Question(**q) for q in QUESTIONS], ignore_calling_hours=True, **more)


@pytest.mark.asyncio
async def test_pending_view_and_cancel(tmp_path):
    manager, ari, mcp = app(tmp_path)
    waiting = await place(mcp, "02 5550 0000")
    assert waiting["status"] == "awaiting_approval" and waiting["approval"] == "needed"
    # In the server's timezone, whatever the machine running the test is set to.
    in_two_hours = datetime.fromtimestamp(time.time() + 7200, ZoneInfo(manager.cfg.timezone))
    later = await place(mcp, "7999", run_at=in_two_hours.strftime("%Y-%m-%d %H:%M"))
    assert later["status"] == "scheduled" and later["approval"] == "not_needed"
    await asyncio.sleep(0.05)  # so "created" differs
    done = await place(mcp, "7998")
    await manager.wait(done["call_id"], 10)

    listed = await tool(mcp, "list_calls")(status="pending")
    assert {c["call_id"] for c in listed} == {waiting["call_id"], later["call_id"]}
    assert all("approval" in c and "created" in c and "transcript" not in c for c in listed)
    assert [c["call_id"] for c in await tool(mcp, "list_calls")(status="awaiting_approval")] == [waiting["call_id"]]
    assert [c["call_id"] for c in await tool(mcp, "list_calls")(status="not_answered")] == [done["call_id"]]
    assert "error" in (await tool(mcp, "list_calls")(status="nonsense"))[0]
    assert "error" in (await tool(mcp, "list_calls")(before="yesterday"))[0]
    everything = await tool(mcp, "list_calls")()
    assert len(everything) == 3 and everything[0]["call_id"] == done["call_id"]
    assert len(await tool(mcp, "list_calls")(limit=1)) == 1
    assert await tool(mcp, "list_calls")(before="2020-01-01T00:00") == []

    assert await tool(mcp, "cancel_call")(later["call_id"]) == {"cancelled": True}
    await manager.wait(later["call_id"], 10)
    cancelled = await tool(mcp, "get_call")(later["call_id"], 0)
    assert cancelled["status"] == "cancelled" and cancelled["outcome"] == "cancelled"
    assert ari.dialled == ["Local/7998@from-internal/n"]  # the cancelled one never dialled
    again = await tool(mcp, "cancel_call")(later["call_id"])
    assert again["cancelled"] is False and "ended" in again["reason"]
    assert (await tool(mcp, "cancel_call")("nope"))["cancelled"] is False
    assert (await tool(mcp, "list_calls")(status="pending"))[0]["call_id"] == waiting["call_id"]


@pytest.mark.asyncio
async def test_cancel_refuses_a_call_being_dialled(tmp_path):
    manager, _, _ = app(tmp_path)
    call = manager.start_call("7999", BRIEF)
    call.status, call.channel_id = "ringing", "chan"
    assert "hang_up" in await manager.cancel(call.id)
    await asyncio.wait_for(call.done.wait(), 10)


@pytest.mark.asyncio
async def test_retries_are_one_call_with_attempts(tmp_path):
    manager, ari, mcp = app(tmp_path)
    assert "error" in await place(mcp, "7999", retry_times=6)
    assert "error" in await place(mcp, "7999", retry_times=1, retry_interval_minutes=1)
    call = manager.start_call("7999", BRIEF, retries=2, retry_minutes=0.002)
    await asyncio.wait_for(call.done.wait(), 20)
    assert len(ari.dialled) == 3 and call.status == "not_answered"
    result = await tool(mcp, "get_call")(call.id, 0)
    assert len(result["attempts"]) == 3 and result["retries_left"] == 0 and result["outcome"] == "not_answered"
    assert all(a["result"] for a in result["attempts"])
    assert "attempts" not in await tool(mcp, "get_call")((await place(mcp, "7998"))["call_id"], 5)


@pytest.mark.asyncio
async def test_a_waiting_retry_is_scheduled_and_can_be_cancelled(tmp_path):
    manager, ari, mcp = app(tmp_path)
    placed = await place(mcp, "7999", retry_times=3, retry_interval_minutes=10)
    for _ in range(100):
        if (await tool(mcp, "get_call")(placed["call_id"], 0)).get("attempts"):
            break
        await asyncio.sleep(0.05)
    waiting = await tool(mcp, "get_call")(placed["call_id"], 0)
    assert waiting["status"] == "scheduled" and waiting["retries_left"] == 2 and waiting["run_at"]
    assert waiting["outcome"] is None and len(waiting["attempts"]) == 1
    assert [c["call_id"] for c in await tool(mcp, "list_calls")(status="pending")] == [placed["call_id"]]
    assert (await tool(mcp, "cancel_call")(placed["call_id"]))["cancelled"]
    await manager.wait(placed["call_id"], 10)
    assert len(ari.dialled) == 1 and manager.get(placed["call_id"])["status"] == "cancelled"


@pytest.mark.asyncio
async def test_retries_stop_outside_calling_hours(tmp_path):
    manager, ari, _ = app(tmp_path, call_hours=("00:00", "23:59"))
    call = manager.start_call("02 5550 0000", BRIEF, approved_by="owner", retries=2, retry_minutes=24 * 60 - 0.5)
    manager.cfg.call_hours  # the next try lands at 23:59:30 or later on some day; force it:
    manager.hours_error = lambda phone, zone, ignore, at=None: "It's late for the callee then." if at else None
    await asyncio.wait_for(call.done.wait(), 20)
    assert len(ari.dialled) == 1 and any("Not tried again: It's late" in n for n in call.notes)
    assert call.schedule["retries"] == 0


def test_which_causes_end_the_retries():
    tried = lambda *causes: [{"cause": c} for c in causes]
    assert retry_stop(tried(17)) is None and retry_stop(tried(None, None)) is None  # busy; no reason given
    assert retry_stop(tried(20, 20, 20)) is None  # switched off: may be on later
    assert "changed" in retry_stop(tried(17, 22)) and retry_stop(tried(1)) and retry_stop(tried(28))
    assert retry_stop(tried(34)) is None and "twice" in retry_stop(tried(34, 34))
    assert retry_stop(tried(34, 38)) is None and retry_stop(tried(34, 17, 34)) is None


def test_answer_sources_follow_the_transcript(tmp_path):
    call = CallState(id="c", phone="7999", brief=BRIEF, owner="Alex", db=Database(tmp_path))
    call.started = time.time() - 60
    call.set_answers({"early": "set before anyone spoke"})
    assert call.sources == {}
    call.add_transcript("agent", "Hi, how much is a room?")
    call.add_transcript("callee", "Two hundred.")
    call.set_answers({"price": "200"})
    call.add_transcript("agent", "And is breakfast included?")
    call.add_transcript("callee", "Yes. Sorry, the room is two twenty.")
    call.set_answers({"price": "220", "breakfast": "yes"})
    call.set_answers({"price": "220", "breakfast": "yes"})  # repeated every turn: no new source
    assert call.sources == {"price": [2, 4], "breakfast": [4]}
    # A line that took long to transcribe goes in before our latest line: the numbers move with it.
    call.add_transcript("agent", "Thanks.", at=time.time())
    assert call.add_transcript("callee", "For two nights.", at=call.started + 1)
    assert call.sources == {"price": [2, 4], "breakfast": [4]}  # it went in after line 4
    saved = call.db.get_call("c")
    assert saved["sources"] == call.sources


@pytest.mark.asyncio
async def test_sources_reach_the_client_and_old_rows_have_none(tmp_path):
    manager, _, mcp = app(tmp_path)
    manager.db.save_call({"id": "old", "created": 1, "phone": "7999", "callee": "x", "brief": BRIEF.to_dict(),
                          "status": "finished", "transcript": [["callee", "hello"]], "answers": {"q": "a"},
                          "sources": {"q": [1]}})
    assert (await tool(mcp, "get_call")("old", 0))["answer_sources"] == {"q": [1]}
    manager.db.save_call({"id": "older", "created": 1, "phone": "7999", "callee": "x", "brief": BRIEF.to_dict(),
                          "status": "finished"})
    result = await tool(mcp, "get_call")("older", 0)
    assert "answer_sources" not in result and result["approval"] == "not_needed"


@pytest.mark.asyncio
async def test_status_read_holds_no_secret_and_no_number(tmp_path):
    manager, _, mcp = app(tmp_path, approved_numbers=["+61 2 5550 1111"], api_token="api-secret",
                           approval_token="approve-secret", ari_password="ari-secret")
    await place(mcp, "02 5550 0000")
    status = await tool(mcp, "get_status")()
    assert status["approval_mode"] == "new_numbers" and status["calls_waiting"] == {"awaiting_approval": 1}
    assert status["pbx_events"] == "off" and "-" in status["calling_hours"]
    text = repr(status)
    for hidden in ("5550", "api-secret", "approve-secret", "ari-secret"):
        assert hidden not in text


@pytest.mark.asyncio
async def test_annotations(tmp_path):
    _, _, mcp = app(tmp_path)
    hints = {t.name: t.annotations for t in await mcp.list_tools()}
    assert set(hints) >= {"place_call", "get_call", "list_calls", "cancel_call", "hang_up", "get_status", "check_setup"}
    for name in ("get_call", "list_calls", "get_status"):
        assert hints[name].read_only_hint and hints[name].open_world_hint is False
    assert hints["place_call"].open_world_hint and not hints["place_call"].read_only_hint
    assert hints["hang_up"].destructive_hint and hints["cancel_call"].destructive_hint
