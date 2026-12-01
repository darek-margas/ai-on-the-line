# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Darek Margas. See NOTICE.
"""Caller ID is withheld per call, and by default from call-centre numbers."""

import asyncio
import dataclasses

import pytest

from phone_agent.calls import CallManager
from phone_agent.db import Database
from phone_agent.dialing import DialRules, dial_string, hides_number, normalize_number, number_identity
from phone_agent.dialog import Brief

from test_call_flow import FakeAri, FakeDialog, FakeSpeech, make_config

ALL = {"fixed_line", "mobile", "toll_free", "shared_cost"}
HIDDEN = "Local/{number}@phone-agent-hidden/n"
BRIEF = Brief(goal="g", callee="c", opening_line="Hi, I'm Alex's assistant.", questions={"q": "q?"})


def rules(**kw) -> DialRules:
    return DialRules(allow=set(ALL), local_area_code="02", **kw)


@pytest.mark.parametrize("phone, hidden", [
    ("136 150", True),            # 13 number
    ("1300 555 123", True),
    ("1800 555 123", False),      # free call: only if DIAL_HIDE_NUMBER_FOR adds toll_free
    ("02 5550 1234", False),      # a landline still sees who rang
    ("5550 1234", False),
    ("0491 570 156", False),
    ("7999", False),              # extension
])
def test_by_default_only_13_numbers_are_hidden(phone, hidden):
    assert hides_number(phone, rules()) is hidden


def test_the_types_are_a_setting():
    r = rules(hide_number_for={"shared_cost", "toll_free"})
    assert hides_number("1800 555 123", r) and hides_number("136 150", r)
    assert not hides_number("136 150", rules(hide_number_for=set()))


def test_prefix_goes_in_front_only_when_hiding():
    r = rules(hide_number_prefix="1831")
    assert dial_string("136 150", r, hide=True) == "1831136150"
    assert dial_string("136 150", r) == "136150"
    assert dial_string("136 150", rules(), hide=True) == "136150"  # no prefix set
    assert dial_string("7999", r, hide=True) == "7999"


def test_the_prefix_is_not_part_of_the_number():
    r = rules(hide_number_prefix="1831")
    assert normalize_number("136 150", r) == "136150"
    assert number_identity("136 150", r) == "136150"


def test_a_blocked_number_is_still_refused():
    with pytest.raises(ValueError):
        dial_string("136 150", rules(hide_number_prefix="1831", block_pattern="136150"), hide=True)


class Dialled(FakeAri):
    def __init__(self):
        super().__init__(0)
        self.endpoints: list[str] = []

    async def originate(self, endpoint, *args, **kwargs):
        self.endpoints.append(endpoint)
        raise RuntimeError("test: not dialling")


async def dialled(tmp_path, phone, hide_number=None, **cfg_changes) -> str:
    cfg = dataclasses.replace(make_config(tmp_path), dial_rules=cfg_changes.pop("rules", rules()), **cfg_changes)
    manager = CallManager(cfg, Database(cfg.data_dir), FakeSpeech(), FakeDialog(), None)
    manager.ari = Dialled()
    call = manager.start_call(phone, BRIEF, hide_number=hide_number)
    await asyncio.wait_for(call.done.wait(), 20)
    return manager.ari.endpoints[0]


async def test_a_13_number_goes_to_the_hidden_endpoint(tmp_path):
    assert await dialled(tmp_path, "136 150", dial_hidden_endpoint=HIDDEN) == "Local/136150@phone-agent-hidden/n"


async def test_a_landline_goes_out_as_usual(tmp_path):
    assert await dialled(tmp_path, "02 5550 1234", dial_hidden_endpoint=HIDDEN) == "Local/0255501234@from-internal/n"


async def test_the_call_can_ask_either_way(tmp_path):
    assert await dialled(tmp_path, "02 5550 1234", True, dial_hidden_endpoint=HIDDEN) == "Local/0255501234@phone-agent-hidden/n"
    assert await dialled(tmp_path, "136 150", False, dial_hidden_endpoint=HIDDEN) == "Local/136150@from-internal/n"


async def test_with_only_a_prefix_it_is_dialled_in_front(tmp_path):
    assert await dialled(tmp_path, "136 150", rules=rules(hide_number_prefix="1831")) == "Local/1831136150@from-internal/n"


async def test_the_endpoint_wins_over_the_prefix(tmp_path):
    got = await dialled(tmp_path, "136 150", rules=rules(hide_number_prefix="1831"), dial_hidden_endpoint=HIDDEN)
    assert got == "Local/136150@phone-agent-hidden/n"


async def test_nothing_is_hidden_until_the_server_knows_how(tmp_path):
    assert await dialled(tmp_path, "136 150") == "Local/136150@from-internal/n"


def test_asking_to_hide_without_a_way_is_refused(tmp_path):
    cfg = dataclasses.replace(make_config(tmp_path), dial_rules=rules())
    manager = CallManager(cfg, Database(cfg.data_dir), None, None, None)
    with pytest.raises(ValueError, match="can't hide the number"):
        manager.start_call("02 5550 1234", BRIEF, hide_number=True)


def test_settings_are_read_and_checked(monkeypatch):
    from phone_agent.config import _dial_rules, _hidden_endpoint
    monkeypatch.setenv("DIAL_HIDE_NUMBER_PREFIX", "1831")
    assert _dial_rules().hide_number_prefix == "1831"
    assert _dial_rules().hide_number_for == {"shared_cost"}
    monkeypatch.setenv("DIAL_HIDE_NUMBER_FOR", "call_centres")
    with pytest.raises(RuntimeError):
        _dial_rules()
    monkeypatch.setenv("DIAL_HIDE_NUMBER_FOR", "shared_cost")
    monkeypatch.setenv("DIAL_HIDE_NUMBER_PREFIX", "hide")
    with pytest.raises(RuntimeError):
        _dial_rules()
    monkeypatch.setenv("DIAL_HIDE_NUMBER_ENDPOINT", HIDDEN)
    assert _hidden_endpoint() == HIDDEN
    monkeypatch.setenv("DIAL_HIDE_NUMBER_ENDPOINT", "Local/136150@phone-agent-hidden")
    with pytest.raises(RuntimeError):
        _hidden_endpoint()
