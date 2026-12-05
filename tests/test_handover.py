# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Darek Margas. See NOTICE.
"""Bringing the owner into a call: two fake lines into the real AudioSocket
server, with fake speech and a fake model. Which line a voice is on is told
apart by loudness, standing in for what was said."""

import asyncio
import dataclasses
import uuid

import numpy as np
import pytest

from phone_agent import audiosocket as ass
from phone_agent import handover
from phone_agent.calls import CallManager
from phone_agent.db import Database
from phone_agent.dialog import Brief, Turn, turn_schema
from phone_agent.handover import Relay, addressed, command, hold_tone, mix, quick_decision, same_words
from test_call_flow import make_config

CALLEE_LOUD, OWNER_LOUD = 10000, 5000
NAMES = ("Jenny", "Jenni", "Jenna")


def tone(amplitude: int, frames: int) -> list[bytes]:
    return [np.full(320, amplitude, dtype=np.int16).tobytes()] * frames  # 20 ms at 16 kHz


class Line:
    """One side of the PBX: connects to the agent, sends audio at real pace,
    keeps what it hears."""

    def __init__(self, port: int, leg_id: str, loud: int):
        self.port, self.leg_id, self.loud = port, leg_id, loud
        self.to_send: list[bytes] = []
        self.heard_peaks: list[int] = []  # loudest sample of each frame received
        self.hung_up_on = False
        self.stop = False
        self.task = asyncio.create_task(self._run())

    def speak(self, seconds: float = 0.6) -> None:
        self.to_send += tone(self.loud, int(seconds * 50))

    def hang_up(self) -> None:
        self.stop = True

    def heard(self, about: int, since: int = 0) -> int:
        """Frames received (from frame number `since`) about as loud as `about`."""
        return sum(abs(p - about) < about * 0.25 for p in self.heard_peaks[since:])

    async def _run(self) -> None:
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        writer.write(ass.encode(ass.KIND_UUID, uuid.UUID(self.leg_id).bytes))

        async def listen():
            try:
                while True:
                    kind, payload = await ass.read_message(reader)
                    if kind == ass.KIND_HANGUP:
                        self.hung_up_on = True
                        return
                    if kind in ass.AUDIO_RATES:
                        self.heard_peaks.append(int(np.abs(np.frombuffer(payload, dtype=np.int16)).max()))
            except (asyncio.IncompleteReadError, ConnectionError):
                self.hung_up_on = True

        listener = asyncio.create_task(listen())
        silence = bytes(640)
        try:
            while not self.stop and not listener.done():
                frame = self.to_send.pop(0) if self.to_send else silence
                writer.write(ass.encode(ass.RATE_KINDS[16000], frame))
                await writer.drain()
                await asyncio.sleep(0.02)
            if self.stop:
                writer.write(ass.encode(ass.KIND_HANGUP))
                await writer.drain()
        except ConnectionError:
            pass
        finally:
            writer.close()
            listener.cancel()


class Pbx:
    """Stands in for ARI: the callee's line comes up at once; the owner's when the test says."""

    def __init__(self, port: int, owner_answers: bool = True):
        self.port, self.owner_answers = port, owner_answers
        self.callee: Line | None = None
        self.owner: Line | None = None
        self.dialled: list[tuple[str, str]] = []
        self.hung_up: list[str] = []

    async def originate(self, endpoint, call_id, caller_id, audiosocket, timeout, channel_id=None,
                        context="phone-agent"):
        self.dialled.append((endpoint, context))
        if context == "phone-agent-owner":
            if self.owner_answers:
                self.owner = Line(self.port, call_id, OWNER_LOUD)
        else:
            self.callee = Line(self.port, call_id, CALLEE_LOUD)
            self.callee.speak()
        return channel_id or "chan"

    async def channel_exists(self, channel_id):
        return True

    async def hangup(self, channel_id):
        self.hung_up.append(channel_id)


class Speech:
    """Text by which line it was: the callee's audio is the louder one."""
    rate = 16000

    def __init__(self, callee: list[str], owner: list[str]):
        self.callee, self.owner = list(callee), list(owner)
        self.answered = False

    async def synthesize(self, text: str) -> bytes:
        return np.full(320 * 10, 3000, dtype=np.int16).tobytes()  # 200 ms, quieter than either person

    async def transcribe(self, pcm: bytes) -> str:
        peak = int(np.abs(np.frombuffer(pcm, dtype=np.int16)).max())
        if peak < 100:
            return ""  # warm-up silence
        lines = self.callee if peak > (CALLEE_LOUD + OWNER_LOUD) / 2 else self.owner
        if lines is self.callee and not self.answered:
            self.answered = True
            return "Hello?"
        return lines.pop(0) if lines else ""


class Dialog:
    def __init__(self, decision=("unclear", "")):
        self.events: list[str] = []
        self.offered: list[bool] = []
        self.briefings: list[str | None] = []
        self.requests: list[str] = []
        self.decision = decision
        self.owner_leaves = False

    async def warm_up(self, brief=None):
        pass

    async def next_turn(self, brief, transcript, answers, event, notes=None, on_sentence=None, bring_owner=False):
        self.events.append(event)
        self.offered.append(bring_owner)
        if len(self.events) == 1:
            return Turn(say="Of course, I'll bring Alex in, one moment.", bring_owner=bring_owner)
        return Turn(say="Thanks for that. Goodbye.", end_call=True, outcome="completed")

    async def briefing_turn(self, brief, transcript, answers, notes=None, heard=None):
        self.briefings.append(heard)
        if heard is None:
            return {"say": "They want the account holder. Shall I put you through?", "decision": "unclear", "message": ""}
        return {"say": "", "decision": self.decision[0], "message": self.decision[1]}

    async def conference_turn(self, brief, transcript, answers, notes=None, request=""):
        self.requests.append(request)
        return {"say": "The claim number is four four two.", "owner_leaves": self.owner_leaves}


@pytest.fixture
def loud_is_speech():
    import phone_agent.vad as vad
    orig = vad.webrtcvad.Vad.is_speech
    vad.webrtcvad.Vad.is_speech = lambda self, frame, rate: max(frame) > 8
    yield
    vad.webrtcvad.Vad.is_speech = orig


async def start(tmp_path, speech, dialog, owner_answers=True, **changes):
    cfg = dataclasses.replace(make_config(tmp_path), handover_to={"desk": "7001"}, agent_name="Jenny",
                              agent_name_variants=("Jenni",), handover_answer_seconds=1, **changes)
    manager = CallManager(cfg, Database(cfg.data_dir), speech, dialog, None)
    server = await asyncio.start_server(manager.handle_audiosocket, "127.0.0.1", 0)
    manager.ari = pbx = Pbx(server.sockets[0].getsockname()[1], owner_answers)
    brief = Brief(goal="Change the address", callee="Insurer claims", opening_line="Hi, I'm Alex's assistant. Have you got a minute?",
                  questions={"reference": "the reference number"}, transfer_to="desk")
    call = manager.start_call("+61 8 5550 1234", brief)
    # They answer "Hello?", hear the opening, and then say what they want.
    await until(lambda: said(call, "agent", "Have you got a minute"), what="the opening")
    await asyncio.sleep(0.4)
    pbx.callee.speak()
    return manager, server, pbx, call


async def until(condition, seconds: float = 15, what: str = "") -> None:
    for _ in range(int(seconds / 0.05)):
        if condition():
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what or condition}")


def said(call, who: str, part: str) -> bool:
    return any(w == who and part in text for w, text in call.transcript)


@pytest.mark.asyncio
async def test_owner_joins_is_heard_and_only_the_owner_can_ask(tmp_path, loud_is_speech):
    speech = Speech(callee=["Hello, can I speak to the account holder?", "Jenny, read me the policy number."],
                    owner=["Put me through.", "It's about the address change.", "Jenny, give them the claim number."])
    dialog = Dialog()
    manager, server, pbx, call = await start(tmp_path, speech, dialog)
    try:
        await until(lambda: pbx.owner is not None, what="the owner being rung")
        assert pbx.dialled[1] == ("Local/7001@from-internal/n", "phone-agent-owner")
        callee, owner = pbx.callee, pbx.owner
        # On hold: the callee hears the tone, and nothing of the briefing.
        await until(lambda: said(call, "agent", "[privately to Alex] They want the account holder"), what="the briefing")
        await asyncio.sleep(0.5)
        assert callee.heard(1400) > 5
        owner.speak()  # "Put me through."
        await until(lambda: said(call, "agent", "Alex's on the line now"), what="the join line")
        await asyncio.sleep(0.6)
        at_callee, at_owner = len(callee.heard_peaks), len(owner.heard_peaks)

        # Each hears the other.
        callee.speak()  # "Jenny, read me the policy number."
        await until(lambda: said(call, "callee", "read me the policy number"), what="the callee's line")
        assert owner.heard(CALLEE_LOUD, at_owner) > 15
        assert dialog.requests == []  # the name on the callee's line asks for nothing
        owner.speak()  # "It's about the address change."
        await until(lambda: said(call, "owner", "address change"), what="the owner's line")
        assert callee.heard(OWNER_LOUD, at_callee) > 15
        assert dialog.requests == []  # the owner talking to the callee, not to the agent

        owner.speak()  # "Jenny, give them the claim number."
        await until(lambda: said(call, "agent", "four four two"), what="the answer")
        assert dialog.requests == ["Jenny, give them the claim number."]
        await asyncio.sleep(0.5)
        assert callee.heard(3000, at_callee) > 5 and owner.heard(3000, at_owner) > 5  # both hear the answer

        owner.hang_up()
        await asyncio.wait_for(call.done.wait(), 20)
    finally:
        server.close()
    assert "has now left" in dialog.events[1]
    assert dialog.offered == [True, True]  # one attempt used; another is allowed
    saved = manager.db.get_call(call.id)
    assert saved["outcome"] == "completed" and saved["status"] == "finished"
    assert any("joined the call" in n for n in saved["notes"]) and any("left the call" in n for n in saved["notes"])
    who = [w for w, _ in saved["transcript"]]
    assert "owner" in who and who[-1] == "agent"
    assert saved["transcript"][-1][1] == "Thanks for that. Goodbye."
    assert len(pbx.hung_up) >= 1  # the owner's channel was hung up


@pytest.mark.asyncio
async def test_owner_does_not_answer(tmp_path, loud_is_speech):
    dialog = Dialog()
    manager, server, pbx, call = await start(tmp_path, Speech(["Can I speak to the customer?"], []), dialog,
                                             owner_answers=False)
    try:
        await asyncio.wait_for(call.done.wait(), 30)
    finally:
        server.close()
    assert "didn't answer" in dialog.events[1] and dialog.briefings == []
    saved = manager.db.get_call(call.id)
    assert any("no answer" in n for n in saved["notes"])
    assert saved["transcript"][-1] == ["agent", "Thanks for that. Goodbye."]
    assert pbx.callee.heard(1400) > 20  # they had the hold tone while it rang


@pytest.mark.asyncio
async def test_owner_gives_something_to_say(tmp_path, loud_is_speech):
    dialog = Dialog(decision=("tell_them", "the reference is on the letter of the third"))
    speech = Speech(["Can I speak to the customer?"], ["Tell them the reference is on the letter of the third."])
    manager, server, pbx, call = await start(tmp_path, speech, dialog)
    try:
        await until(lambda: said(call, "agent", "[privately to Alex] They want"), what="the briefing")
        pbx.owner.speak()
        await asyncio.wait_for(call.done.wait(), 20)
    finally:
        server.close()
    assert "the reference is on the letter of the third" in dialog.events[1]
    assert dialog.briefings == [None, "Tell them the reference is on the letter of the third."]
    saved = manager.db.get_call(call.id)
    assert ["owner", "[privately] Tell them the reference is on the letter of the third."] in saved["transcript"]
    assert pbx.owner.hung_up_on  # the owner's line was closed; they never met the callee
    assert pbx.owner.heard(CALLEE_LOUD) == 0 and pbx.callee.heard(OWNER_LOUD) == 0


@pytest.mark.asyncio
async def test_owner_says_carry_on_and_callee_hanging_up_ends_it(tmp_path, loud_is_speech):
    dialog = Dialog()
    manager, server, pbx, call = await start(tmp_path, Speech(["The account holder, please."], ["Try harder."]), dialog)
    try:
        await until(lambda: said(call, "agent", "[privately to Alex] They want"), what="the briefing")
        pbx.owner.speak()
        await asyncio.wait_for(call.done.wait(), 20)
    finally:
        server.close()
    assert "won't join" in dialog.events[1] and dialog.briefings == [None]  # stock phrase: no model needed

    dialog = Dialog()
    manager, server, pbx, call = await start(tmp_path / "b", Speech(["The account holder."], ["I'll take it."]), dialog)
    try:
        await until(lambda: said(call, "agent", "[privately to Alex] They want"), what="the briefing")
        pbx.owner.speak()
        await until(lambda: said(call, "agent", "on the line now"), what="the join")
        pbx.callee.hang_up()
        await asyncio.wait_for(call.done.wait(), 20)
        await until(lambda: pbx.owner.hung_up_on, what="the owner's line closing")
    finally:
        server.close()
    assert manager.db.get_call(call.id)["outcome"] == "handed_over" and len(dialog.events) == 1


@pytest.mark.asyncio
async def test_transfer_to_must_be_a_name_the_server_knows(tmp_path):
    cfg = dataclasses.replace(make_config(tmp_path), handover_to={"desk": "7001"})
    manager = CallManager(cfg, Database(cfg.data_dir), None, None, None)
    brief = lambda to: Brief(goal="g", callee="c", opening_line="Hi, assistant", questions={"q": "q"}, transfer_to=to)
    with pytest.raises(ValueError, match="HANDOVER_TO"):
        manager.start_call("7999", brief("0491 570 156"))  # a number of the client's choosing
    with pytest.raises(ValueError, match="HANDOVER_TO"):
        manager.start_call("7999", brief("mobile"))
    assert manager.handover_number(brief("Desk ")) == "7001" and manager.handover_number(brief("")) is None
    inbound = dataclasses.replace(brief("desk"), direction="inbound")
    assert manager.handover_number(inbound) is None
    none_set = CallManager(dataclasses.replace(cfg, handover_to={}, data_dir=str(tmp_path / "n")),
                           Database(str(tmp_path / "n")), None, None, None)
    with pytest.raises(ValueError, match="none are set"):
        none_set.start_call("7999", brief("desk"))


def test_name_at_the_edges_only():
    assert addressed("Jenny, what did he say the excess was?", NAMES)
    assert addressed("What was it, Jenni?", NAMES) and addressed("Tell me, Jenna, what was it", NAMES)
    assert not addressed("I spoke to someone called Jenny about this last week and she said no", NAMES)
    assert not addressed("", NAMES) and not addressed("What was the excess?", NAMES)
    assert addressed("Assistant, the claim number please", ("assistant",))


def test_commands_and_decisions():
    assert command("Jenny, leave the call.", NAMES) == "leave"
    assert command("Jenny, stay quiet", NAMES) == "quiet"
    assert command("Leave the call", NAMES) is None  # not addressed
    assert command("Jenny, please continue and let me drop off", NAMES) is None  # the owner leaving, not the agent
    assert command("Jenny, I have to leave the call now", NAMES) is None
    assert quick_decision("Yeah, put me through") == "join" and quick_decision("I'll take it") == "join"
    assert quick_decision("No, try harder") == "try_harder" and quick_decision("you carry on") == "try_harder"
    assert quick_decision("Tell them I'm in a meeting") is None


def test_echo_mixing_and_the_relay():
    assert same_words("read me the policy number", "Jenny, read me the policy number please")
    assert not same_words("give them the claim number", "read me the policy number")
    assert not same_words("yes", "yes")  # too short to call
    loud = np.full(320, 30000, dtype=np.int16).tobytes()
    assert np.frombuffer(mix(loud, loud), dtype=np.int16).max() == 32767  # clipped, not wrapped
    assert mix(loud, None) == loud
    relay = Relay(640)
    relay.push(bytes(100))
    assert relay.pop() is None
    relay.push(bytes(640 * 30))  # the reader is behind: the oldest goes
    assert len(relay.buf) <= handover.RELAY_MAX_FRAMES * 640
    assert len(relay.pop()) == 640
    frames = hold_tone(16000)
    assert len(frames) == 200 and all(len(f) == 640 for f in frames)
    assert np.abs(np.frombuffer(b"".join(frames), dtype=np.int16)).max() < 2000


def test_schema_offers_bring_owner_only_when_asked():
    assert "bring_owner" not in turn_schema(["q"])["properties"]
    schema = turn_schema(["q"], bring_owner=True)
    assert "bring_owner" in schema["properties"] and "bring_owner" in schema["required"]
