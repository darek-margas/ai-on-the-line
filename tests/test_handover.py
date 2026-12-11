# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Darek Margas. See NOTICE.
"""Bringing the owner into a call: two fake lines into the real AudioSocket
server, with fake speech and a fake model. Which line a voice is on is told
apart by loudness, standing in for what was said."""

import asyncio
import dataclasses
import time
import uuid

import numpy as np
import pytest

from phone_agent import audiosocket as ass
from phone_agent import handover
from phone_agent.config import HandoverPhone as Phone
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
    changes = {"handover_to": {"handover_01": Phone("Desk", "7001")}, **changes}
    cfg = dataclasses.replace(make_config(tmp_path), agent_name="Jenny",
                              agent_name_variants=("Jenni",), handover_answer_seconds=1, **changes)
    manager = CallManager(cfg, Database(cfg.data_dir), speech, dialog, None)
    server = await asyncio.start_server(manager.handle_audiosocket, "127.0.0.1", 0)
    manager.ari = pbx = Pbx(server.sockets[0].getsockname()[1], owner_answers)
    brief = Brief(goal="Change the address", callee="Insurer claims", opening_line="Hi, I'm Alex's assistant. Have you got a minute?",
                  questions={"reference": "the reference number"}, transfer_to="handover_01")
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
    phones = {"handover_01": Phone("Desk phone", "7001"), "handover_02": Phone("Alex Mobile", "0491 570 156")}
    cfg = dataclasses.replace(make_config(tmp_path), handover_to=phones)
    manager = CallManager(cfg, Database(cfg.data_dir), None, None, None)
    brief = lambda to: Brief(goal="g", callee="c", opening_line="Hi, assistant", questions={"q": "q"}, transfer_to=to)
    with pytest.raises(ValueError, match=r"handover_01 \(Desk phone\); handover_02 \(Alex Mobile\)"):
        manager.start_call("7999", brief("0491 570 156"))  # a number of the client's choosing
    with pytest.raises(ValueError, match="HANDOVER phones"):
        manager.start_call("7999", brief("mobile"))  # part of a name is not the name
    assert manager.handover_number(brief(" desk  PHONE ")) == "7001" and manager.handover_number(brief("")) is None
    assert manager.handover_number(brief("Handover_02")) == "0491 570 156"
    # By name or by id, the call keeps the id: renaming the phone later doesn't lose it.
    by_name = manager.start_call("7999", brief("alex mobile"), run_at=time.time() + 3600)
    assert by_name.brief.transfer_to == "handover_02"
    inbound = dataclasses.replace(brief("handover_01"), direction="inbound")
    assert manager.handover_number(inbound) is None
    with pytest.raises(ValueError, match="HANDOVER phones"):
        manager.start_call("7999", inbound)
    none_set = CallManager(dataclasses.replace(cfg, handover_to={}, data_dir=str(tmp_path / "n")),
                           Database(str(tmp_path / "n")), None, None, None)
    with pytest.raises(ValueError, match="none are set"):
        none_set.start_call("7999", brief("desk"))


def test_handover_phones_come_from_numbered_settings():
    from phone_agent.config import _handover_targets
    env = {"HANDOVER_02": "Alex Mobile, 0491 570 156", "HANDOVER_01": " Desk  phone , 101", "HANDOVER_03": "",
           "HANDOVER_ANSWER_SECONDS": "30", "HANDOVER_10": "Sam's mobile,  Sam , 0491 570 110"}
    assert _handover_targets(env) == {"handover_01": Phone("Desk phone", "101"), "handover_02": Phone("Alex Mobile", "0491 570 156"),
                                      "handover_10": Phone("Sam's mobile", "0491 570 110", "Sam")}
    assert _handover_targets({}) == {}
    with pytest.raises(RuntimeError, match="HANDOVER_01=Desk phone, 101"):
        _handover_targets({"HANDOVER_01": "101"})
    with pytest.raises(RuntimeError, match="in the middle"):
        _handover_targets({"HANDOVER_01": "Beach house, kitchen, Sam, 101"})
    with pytest.raises(RuntimeError, match="used by another"):
        _handover_targets({"HANDOVER_01": "Desk, 101", "HANDOVER_02": "desk, 102"})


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
    assert same_words("Jenny, quiet.", "jenny quiet") and same_words("Jenny, stop", "Jenny, stop that please")
    assert not same_words("Jenny, stop", "please stop")  # two words: both, or it isn't the same line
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


# ---- findings from the 5 December review ----

def test_negated_stock_phrases_are_left_to_the_model():
    for text in ("Don't put me through.", "Don’t connect me yet.", "Do not put me on", "I won't join, sorry",
                 "Don't try harder.", "No need to keep trying", "Put me through, no wait, keep trying"):
        assert quick_decision(text) is None, text
    assert quick_decision("No, put me through") == "join"  # "no" answers something else; the phrase stands
    assert quick_decision("I can't talk right now") == "try_harder"
    for text in ("Jenny, don't leave the call.", "Jenny, please don't stop talking", "Jenny, don't be quiet"):
        assert command(text, NAMES) is None, text
    assert command("Jenny, not now", NAMES) == "quiet"


# ---- findings from the second 7 December review ----

def test_a_question_is_not_a_decision():
    for text in ("Put me through?", "Connect me? Now?", "I'll take it?", "Keep trying?"):
        assert quick_decision(text, NAMES) is None, text
    assert quick_decision("Put me through.", NAMES) == "join"


def test_leave_and_quiet_only_when_that_is_all_that_was_said():
    for text in ("Jenny, before you leave the call, tell me the price.", "Jenny, when I leave the call, carry on",
                 "Jenny, leave the call if they ask you to", "Jenny, don't leave us", "Jenny, why not now?",
                 "Jenny, tell them to stop talking", "Jenny, is it quiet there?"):
        assert command(text, NAMES) is None, text
    for text in ("Jenny, leave the call.", "Jenny, leave the call now please.", "Okay Jenny, you can leave us to it",
                 "Please drop off the line, Jenny", "Jenny, could you leave the call?"):
        assert command(text, NAMES) == "leave", text
    for text in ("Jenny, quiet please", "Jenny, be quiet for a moment", "Stop talking, Jenny", "Jenny, quiet"):
        assert command(text, NAMES) == "quiet", text


@pytest.mark.asyncio
async def test_owner_who_hangs_up_while_being_put_through_is_not_announced(tmp_path, loud_is_speech, monkeypatch):
    from phone_agent import handover

    speech = Speech(callee=["Can I speak to the account holder?"], owner=["Put me through."])
    dialog = Dialog()
    waiting = asyncio.Event()

    async def slow(self, timeout):
        waiting.set()
        await asyncio.sleep(1.0)  # the last of the briefing is still being said

    monkeypatch.setattr(handover.OwnerLeg, "wait_said", slow)
    manager, server, pbx, call = await start(tmp_path, speech, dialog)
    try:
        await until(lambda: pbx.owner is not None, what="the owner being rung")
        await until(lambda: said(call, "agent", "[privately to Alex]"), what="the briefing")
        await asyncio.sleep(0.3)
        pbx.owner.speak()
        await asyncio.wait_for(waiting.wait(), 15)
        pbx.owner.hang_up()
        await asyncio.wait_for(call.done.wait(), 30)
    finally:
        server.close()
    assert not said(call, "agent", "Alex's on the line now")
    assert not any("joined the call" in n for n in call.notes)
    assert any("hung up before being connected" in n for n in call.notes)
    assert "agreed to join and then hung up" in dialog.events[-1]


@pytest.mark.asyncio
async def test_a_newer_line_from_the_owner_overrides_a_decision_still_being_read(tmp_path, loud_is_speech):
    speech = Speech(callee=["Can I speak to the account holder?"],
                    owner=["Hmm, well, I suppose so.", "Actually, tell them I'm in a meeting."])
    dialog = Dialog()
    asked = asyncio.Event()

    async def turn(brief, transcript, answers, notes=None, heard=None):
        dialog.briefings.append(heard)
        if heard is None:
            return {"say": "They want the account holder. Shall I put you through?", "decision": "unclear",
                    "message": ""}
        if "suppose" in heard:
            asked.set()
            await asyncio.sleep(1.5)  # the model reads a yes into it; the owner goes on talking
            return {"say": "", "decision": "join", "message": ""}
        return {"say": "", "decision": "tell_them", "message": "Alex is in a meeting"}

    dialog.briefing_turn = turn
    manager, server, pbx, call = await start(tmp_path, speech, dialog)
    try:
        await until(lambda: pbx.owner is not None, what="the owner being rung")
        await until(lambda: said(call, "agent", "[privately to Alex]"), what="the briefing")
        await asyncio.sleep(0.3)
        pbx.owner.speak()
        await asyncio.wait_for(asked.wait(), 15)
        pbx.owner.speak()
        await asyncio.wait_for(call.done.wait(), 30)
    finally:
        server.close()
    assert not said(call, "agent", "Alex's on the line now")
    assert not any("joined the call" in n for n in call.notes)
    assert any("tell them: Alex is in a meeting" in n for n in call.notes)


def test_a_request_that_waited_too_long_is_stale():
    second = bytes(16000 * 2)
    assert not handover.stale(100.0, second * 5, 16000, now=100.0 + 5 + handover.STALE_SECONDS - 1)
    assert handover.stale(100.0, second * 5, 16000, now=100.0 + 5 + handover.STALE_SECONDS + 1)


class DeadWriter:
    """A socket that still opens but can't be written to."""

    def write(self, data):
        pass

    async def drain(self):
        raise ConnectionResetError("gone")

    def close(self):
        pass


@pytest.mark.asyncio
async def test_owner_leg_that_cannot_be_written_to_ends_even_if_its_reader_stays_open():
    heard: asyncio.Queue = asyncio.Queue()
    leg = handover.OwnerLeg(asyncio.StreamReader(), DeadWriter(), 16000, "chan", heard)  # the reader never ends
    leg.joined = True
    who, what, _ = await asyncio.wait_for(heard.get(), 2)
    assert (who, what) == ("owner", handover.HANGUP)
    assert leg.gone and not leg.joined
    await leg.close()
    assert heard.empty()  # told once, and closing it ourselves says nothing more


async def joined(tmp_path, speech, dialog, **changes):
    manager, server, pbx, call = await start(tmp_path, speech, dialog, **changes)
    await until(lambda: pbx.owner is not None, what="the owner being rung")
    await until(lambda: said(call, "agent", "[privately to Alex]"), what="the briefing")
    await asyncio.sleep(0.3)
    pbx.owner.speak()  # "Put me through."
    await until(lambda: said(call, "agent", "Alex's on the line now"), what="the join line")
    await asyncio.sleep(0.6)
    return manager, server, pbx, call


@pytest.mark.asyncio
async def test_callee_words_echoed_on_the_owner_line_are_not_the_owner_asking(tmp_path, loud_is_speech):
    # The owner is on speaker: the callee's sentence comes back on the owner's line at the same moment.
    echoed = "Jenny, leave the call now please."
    speech = Speech(callee=["Can I speak to the account holder?", echoed], owner=["Put me through.", echoed])
    dialog = Dialog()
    manager, server, pbx, call = await joined(tmp_path, speech, dialog)
    try:
        pbx.callee.speak()
        pbx.owner.speak()
        await until(lambda: said(call, "callee", "leave the call now"), what="the callee's line")
        await asyncio.sleep(1.5)
        assert not said(call, "owner", "leave the call now")
        assert not said(call, "agent", "leave you to it") and dialog.requests == []
        pbx.owner.hang_up()
        await asyncio.wait_for(call.done.wait(), 20)
    finally:
        server.close()


@pytest.mark.asyncio
async def test_after_leave_nothing_more_is_transcribed(tmp_path, loud_is_speech):
    speech = Speech(callee=["Can I speak to the account holder?", "So the address is wrong.", "Never heard."],
                    owner=["Put me through.", "Jenny, leave the call.", "Never heard either."])
    dialog = Dialog()
    manager, server, pbx, call = await joined(tmp_path, speech, dialog)
    try:
        pbx.owner.speak()  # "Jenny, leave the call."
        await until(lambda: said(call, "agent", "stopped listening"), what="the agent leaving")
        left_with = (list(speech.callee), list(speech.owner))
        at_callee, at_owner = len(pbx.callee.heard_peaks), len(pbx.owner.heard_peaks)
        pbx.callee.speak(1.0)
        await asyncio.sleep(1.6)
        pbx.owner.speak(1.0)
        await asyncio.sleep(2.0)
        assert (speech.callee, speech.owner) == left_with  # no speech recognition on either line
        assert pbx.owner.heard(CALLEE_LOUD, at_owner) > 15 and pbx.callee.heard(OWNER_LOUD, at_callee) > 15
        pbx.callee.hang_up()
        await asyncio.wait_for(call.done.wait(), 20)
    finally:
        server.close()
    assert manager.db.get_call(call.id)["outcome"] == "handed_over"


@pytest.mark.asyncio
async def test_briefing_that_stalls_is_cut_off_and_the_callee_gets_the_agent_back(tmp_path, loud_is_speech, monkeypatch):
    monkeypatch.setattr(handover, "BRIEFING_MAX_SECONDS", 2)

    class Stalled(Dialog):
        async def briefing_turn(self, brief, transcript, answers, notes=None, heard=None):
            await asyncio.sleep(60)  # a model that doesn't come back

    dialog = Stalled()
    speech = Speech(callee=["Can I speak to the account holder?"], owner=[])
    manager, server, pbx, call = await start(tmp_path, speech, dialog)
    try:
        await asyncio.wait_for(call.done.wait(), 25)
    finally:
        server.close()
    assert "gave no clear answer" in dialog.events[1]
    saved = manager.db.get_call(call.id)
    assert any("took too long" in n for n in saved["notes"]) and saved["outcome"] == "completed"
    assert len(pbx.hung_up) >= 1  # the owner's channel was hung up


# ---- findings from the 7 December review ----

def test_a_stock_phrase_inside_a_longer_sentence_decides_nothing():
    for text in ("Before you put me through, tell me who is calling.", "Wait before you connect me.",
                 "When I say put me through, you can connect me.", "Put me through if it's about the claim",
                 "Who is it? I'll take it if it's the insurer", "Should you carry on or not?",
                 "Keep trying for a minute and then put me through"):
        assert quick_decision(text, NAMES) is None, text
    for text in ("Put me through.", "Yes, put me through please", "Okay Jenny, connect me", "Go ahead and put me on",
                 "You can put me through now", "I'll take the call", "Sure, I'll talk to them, thanks",
                 "Patch me in, Jenny"):
        assert quick_decision(text, NAMES) == "join", text
    for text in ("You carry on yourself", "No, keep trying", "Just handle it, please", "Sorry, I can't talk right now"):
        assert quick_decision(text, NAMES) == "try_harder", text


def test_segmenter_reset_drops_a_half_heard_utterance(loud_is_speech):
    from phone_agent.vad import Segmenter

    seg = Segmenter(rate=16000)
    loud = np.full(320, 9000, dtype=np.int16).tobytes()
    assert ("start", None) in seg.push(loud * 20)
    assert seg.in_speech
    seg.reset()
    assert not seg.in_speech
    assert seg.push(bytes(640) * 60) == []  # the silence that would have ended it ends nothing


class QuietWriter:
    def __init__(self):
        self.closed = False

    def write(self, data):
        pass

    async def drain(self):
        pass

    def close(self):
        self.closed = True


class LoneSession:
    """Just enough of a call's session to run a handover against."""
    rate = 16000

    async def _tts(self, text: str) -> bytes:
        return bytes(640)

    def __init__(self, line):
        import types

        self.line, self.hung_up, self.mode = line, False, "call"
        self.agent_names = NAMES
        self.side: asyncio.Queue = asyncio.Queue()
        self.hung_up_legs: list[str] = []
        self.handover_seconds = 0.0
        self.owner_leg = None
        self._hold_tone: list[bytes] = []
        self.outcomes: list[str] = []
        self.call = types.SimpleNamespace(id="c", owner="Alex", notes=[], transcript=[],
                                          add_transcript=lambda who, text, at=None: None,
                                          set_outcome=self.outcomes.append)

    async def _wait_drained(self, timeout=None):
        pass

    async def bring_owner(self):
        self.hung_up = True  # the callee hangs up in the moment the owner answers
        return self.line

    async def hang_up_leg(self, channel_id):
        self.hung_up_legs.append(channel_id)

    def _hangup_outcome(self):
        return "hung_up"


@pytest.mark.asyncio
async def test_owner_answering_as_the_callee_hangs_up_is_not_left_on_the_line():
    writer = QuietWriter()
    session = LoneSession((asyncio.StreamReader(), writer, "owner-chan"))
    assert await handover.Handover(session).run() is None
    assert session.hung_up_legs == ["owner-chan"] and writer.closed
    assert session.owner_leg is None and session.mode == "call" and session.outcomes == ["hung_up"]


@pytest.mark.asyncio
async def test_a_callee_hang_up_is_taken_before_anything_said():
    session = LoneSession(None)
    h = handover.Handover(session)
    line = bytes(640)
    session.side.put_nowait(("callee", line, 1.0))
    session.side.put_nowait(("owner", line, 2.0))
    session.side.put_nowait(("owner", handover.HANGUP, 3.0))
    session.side.put_nowait(("callee", handover.HANGUP, 4.0))
    first = await h._next(1)
    assert first[0] == "callee" and first[1] is handover.HANGUP
    second = await h._next(1)
    assert second[0] == "owner" and second[1] is line  # then the owner's line, before the owner's own hang-up
    third = await h._next(1)
    assert third[0] == "owner" and third[1] is handover.HANGUP


@pytest.mark.asyncio
async def test_callee_lines_are_not_transcribed_once_someone_hung_up_and_only_a_few_at_a_time():
    import types

    session = LoneSession(None)
    session.segmenter = types.SimpleNamespace(in_speech=False)
    session._speech_began = 10.0
    session._speaking_line = ""
    heard: list[bytes] = []

    async def stt(pcm):
        heard.append(pcm)
        return "something they said"

    session._stt = stt
    h = handover.Handover(session)
    lines = [bytes([n]) * 640 for n in range(1, 6)]
    for pcm in lines:
        session.side.put_nowait(("callee", pcm, 10.0))
    await h._callee_lines_first(10.0)
    assert heard == lines[:handover.CALLEE_LINES_AT_ONCE]  # the rest wait their turn
    assert [item[1] for item in h._take_waiting()] == lines[handover.CALLEE_LINES_AT_ONCE:]

    heard.clear()
    session.side.put_nowait(("callee", lines[0], 10.0))
    session.side.put_nowait(("callee", handover.HANGUP, 10.5))
    await h._callee_lines_first(10.0)
    assert heard == [] and session.side.qsize() == 2


@pytest.mark.asyncio
async def test_an_answer_that_comes_after_the_owner_hung_up_is_not_spoken(tmp_path, loud_is_speech):
    speech = Speech(callee=["Can I speak to the account holder?"],
                    owner=["Put me through.", "Jenny, what was the claim number?"])
    dialog = Dialog()
    manager, server, pbx, call = await joined(tmp_path, speech, dialog)
    asked = asyncio.Event()
    answer = dialog.conference_turn

    async def slow(*args, **kwargs):
        asked.set()
        await asyncio.sleep(1.5)  # the model thinks; the owner hangs up meanwhile
        return await answer(*args, **kwargs)

    dialog.conference_turn = slow
    try:
        pbx.owner.speak()
        await asyncio.wait_for(asked.wait(), 15)
        pbx.owner.hang_up()
        await asyncio.wait_for(call.done.wait(), 30)
    finally:
        server.close()
    assert dialog.requests == ["Jenny, what was the claim number?"]
    assert not said(call, "agent", "The claim number is four four two.")
    assert any("left the call" in n for n in call.notes)


@pytest.mark.asyncio
async def test_the_call_page_names_the_phone_and_its_number(tmp_path):
    from starlette.testclient import TestClient

    from phone_agent.server import build_app

    phones = {"handover_01": Phone("Desk phone", "7001"), "handover_02": Phone("Alex Mobile", "0491 570 156")}
    cfg = dataclasses.replace(make_config(tmp_path), handover_to=phones)
    manager = CallManager(cfg, Database(cfg.data_dir), None, None, None)
    brief = Brief(goal="g", callee="c", opening_line="Hi, assistant", questions={"q": "q"}, transfer_to="Alex mobile")
    call = manager.start_call("7999", brief, run_at=time.time() + 3600)
    client = TestClient(build_app(cfg, manager, manager.db, None, None, None).streamable_http_app())
    page = client.get(f"/calls/{call.id}").text
    assert "ring you on <b>Alex Mobile</b> (0491 570 156, handover_02)" in page
    # The phone is taken out of the settings while the call waits: the page says so.
    manager.cfg = dataclasses.replace(cfg, handover_to={"handover_01": phones["handover_01"]})
    assert "no longer in the settings" in client.get(f"/calls/{call.id}").text
    assert manager.handover_number(manager.calls[call.id].brief) is None


@pytest.mark.asyncio
async def test_the_phone_can_be_changed_while_the_call_waits(tmp_path):
    from starlette.testclient import TestClient

    from phone_agent.server import build_app

    phones = {"handover_01": Phone("Desk phone", "7001"), "handover_02": Phone("Alex Mobile", "0491 570 156")}
    cfg = dataclasses.replace(make_config(tmp_path), handover_to=phones)
    manager = CallManager(cfg, Database(cfg.data_dir), None, None, None)
    brief = Brief(goal="g", callee="c", opening_line="Hi, assistant", questions={"q": "q"})
    call = manager.start_call("7999", brief, run_at=time.time() + 3600)
    assert manager.set_transfer_to(call.id, "desk phone") is None and call.brief.transfer_to == "handover_01"
    assert manager.db.get_call(call.id)["brief"]["transfer_to"] == "handover_01"  # survives a restart
    assert "HANDOVER phones" in manager.set_transfer_to(call.id, "0491 570 999") and call.brief.transfer_to == "handover_01"
    # The owner's page: the phones by name and number, the current one selected.
    client = TestClient(build_app(cfg, manager, manager.db, None, None, None).streamable_http_app(), follow_redirects=False)
    page = client.get(f"/calls/{call.id}").text
    assert "<option value='handover_01' selected>Desk phone (7001)</option>" in page
    assert client.post(f"/calls/{call.id}/handover", data={"to": "handover_02"}).status_code == 303
    assert manager.handover_number(call.brief) == "0491 570 156"
    assert client.post(f"/calls/{call.id}/handover", data={"to": ""}).status_code == 303
    assert call.brief.transfer_to == "" and manager.handover_number(call.brief) is None
    assert client.post(f"/calls/{call.id}/handover", data={"to": "0491 570 999"}).status_code == 409
    # Once it is on the line it is too late.
    call.status = "connected"
    assert "too late" in manager.set_transfer_to(call.id, "handover_01")
    assert "/handover" not in client.get(f"/calls/{call.id}").text
    assert "no such call" in manager.set_transfer_to("nope", "handover_01")


def test_the_hold_loop_has_a_spoken_line_every_twenty_seconds():
    from phone_agent import handover

    spoken = np.full(16000, 3000, dtype=np.int16).tobytes()  # one second
    loop = handover.hold_loop(16000, spoken)
    peaks = [int(np.abs(np.frombuffer(f, dtype=np.int16)).max()) for f in loop]
    assert len(loop) == 50 * 23  # 20 s of notes, then a second of quiet, the line, a second of quiet
    assert max(peaks[:1000]) < 1500 and sum(p > 1000 for p in peaks[:1000]) > 50  # the notes, five times
    assert peaks[1000:1050] == [0] * 50 and peaks[1050:1100] == [3000] * 50 and peaks[1100:] == [0] * 50


@pytest.mark.asyncio
async def test_the_callee_on_hold_gets_the_loop_with_the_line(tmp_path, loud_is_speech):
    from phone_agent import handover

    manager, server, pbx, call = await start(tmp_path, Speech(["Can I speak to the customer?"], []), Dialog(),
                                             owner_answers=False)
    made = []
    real = handover.hold_loop
    handover.hold_loop = lambda rate, spoken: made.append(len(spoken)) or real(rate, spoken)
    try:
        await asyncio.wait_for(call.done.wait(), 30)
    finally:
        handover.hold_loop = real
        server.close()
    assert made == [320 * 10 * 2 * 2]  # both sentences of the line, synthesised once


@pytest.mark.asyncio
async def test_someone_else_answering_the_phone_is_named_in_the_owners_place(tmp_path, loud_is_speech):
    """Sam's phone is on the list: Sam is rung, greeted, announced and written down as Sam, not as Alex."""
    dialog = Dialog()
    seen = {}
    real_turn, real_briefing = dialog.next_turn, dialog.briefing_turn

    async def next_turn(*args, joins="", **more):
        seen["turn"] = joins
        return await real_turn(*args, **more)

    async def briefing_turn(*args, joins="", **more):
        seen["briefing"] = joins
        return await real_briefing(*args, **more)

    dialog.next_turn, dialog.briefing_turn = next_turn, briefing_turn
    manager, server, pbx, call = await start(
        tmp_path, Speech(["Can I speak to the customer?"], ["Put me through"]), dialog,
        handover_to={"handover_01": Phone("Sam's mobile", "7001", "Sam")})
    try:
        await until(lambda: pbx.owner is not None, what="Sam being rung")
        await until(lambda: said(call, "agent", "[privately to Sam] They want the account holder"), what="the briefing")
        pbx.owner.speak()  # "Put me through"
        await until(lambda: said(call, "agent", "Sam's on the line now"), what="the join line")
        pbx.owner.hang_up()
        await asyncio.wait_for(call.done.wait(), 20)
    finally:
        server.close()
    saved = manager.db.get_call(call.id)
    spoken = " | ".join(text for who, text in saved["transcript"] if who == "agent")
    assert seen == {"turn": "Sam", "briefing": "Sam"}
    assert "rang Sam]" in spoken and "Hi Sam, it's Alex's assistant." in spoken and "Sam's on the line now." in spoken
    assert "Hi Alex" not in spoken and "Alex's on the line" not in spoken
    assert any("Sam joined the call" in n for n in saved["notes"])
    assert manager.handover_person("handover_01") == "Sam"


def test_the_model_is_told_who_is_on_the_line_and_for_whom():
    from phone_agent import dialog as d

    rule = d.HANDOVER_RULE.format(owner="Alex", person="Sam", line="x") + d.STAND_IN_RULE.format(owner="Alex", person="Sam")
    assert "Sam can be rung" in rule and "asks for Alex, the customer" in rule and "Sam is not Alex" in rule
    briefing = d.BRIEFING_PROMPT.format(owner="Alex", person="Sam")
    assert briefing.startswith("You are Alex's AI phone assistant. You were on a call for Alex")
    assert "talking to Sam privately" in briefing and "Sam's reply is given" in briefing
    three = d.CONFERENCE_PROMPT.format(owner="Alex", person="Sam", must_not="m")
    assert three.startswith("You are Alex's AI phone assistant") and "Only Sam's lines are requests" in three
    # With the owner on the line nothing changes from before.
    assert "{" not in d.BRIEFING_PROMPT.format(owner="Alex", person="Alex")
