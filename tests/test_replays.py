# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Darek Margas. See NOTICE.
"""Real calls from 30 November 2026, replayed: what the other end said, in the
order and rhythm it came, with the model's choices scripted. Each of these went
wrong on the day because a rule in the conversation loop overruled a correct
choice by the model."""

import asyncio
import time
import uuid

from phone_agent.calls import CallState, how_it_ended
from phone_agent.db import Database
from phone_agent.dialog import Brief, Turn
from phone_agent import session as session_mod
from phone_agent.session import CallSession, voicemail_greeting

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
        self.events: list[str] = []

    async def next_turn(self, brief, transcript, answers, event, notes=None, on_sentence=None):
        self.calls += 1
        last = next((text for who, text in reversed(transcript) if who == "callee"), "")
        self.saw.append(last)
        self.events.append(event)
        await asyncio.sleep(self.seconds)
        chosen = self.choose(transcript)
        if isinstance(chosen, Turn):
            return chosen
        say, dtmf = chosen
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


# Centrelink, 30 November: a voice system, a queue, then a person


QUEUE_LINE = ("You can do this anytime through your Centrelink online account in myGov or by speaking to one of our "
              "service officers.")


def test_speaking_to_someone_is_not_someone_speaking():
    """Fifteen minutes into the queue a recorded "...by speaking to one of our service
    officers" was taken for a person picking up, and got our whole introduction."""
    assert not session_mod.person_after_hold(QUEUE_LINE + " Thank you.")
    assert not session_mod.PERSON_CUE.search(QUEUE_LINE)
    assert session_mod.PERSON_CUE.search("Whitegoods, Sam speaking.")
    assert session_mod.person_after_hold("Welcome to reservations. You're speaking with Joffrey. How can I help?")
    assert session_mod.person_after_hold("Hi, this is Jesse at Services Australia. How can I help you?")


async def thinks_slowly(tmp_path, monkeypatch, said_so_far: str) -> Replay:
    monkeypatch.setattr(session_mod, "FILLER_AFTER_SECONDS", 0.05)
    replay = Replay(tmp_path, lambda transcript: ("Child Care Subsidy, general question.", ""), model_seconds=0.4)
    replay.session.call.add_transcript("agent", said_so_far)
    replay.session.call.add_transcript("callee", "So, tell me in a few words what's the reason for your call.")
    await replay.session._turn_with_filler("They asked why you're calling.", they_spoke=True)
    return replay


async def test_no_filler_to_a_voice_system(tmp_path, monkeypatch):
    """"Let me see." went out to Centrelink's voice system five times. To a speech
    recogniser that is the answer to its question."""
    replay = await thinks_slowly(tmp_path, monkeypatch, "I don't have a number. It's a general question.")
    assert not replay.session._last_filler


async def test_filler_is_still_said_to_a_person(tmp_path, monkeypatch):
    replay = await thinks_slowly(tmp_path, monkeypatch, "Hi, I'm Alex's assistant, calling about powered sites.")
    assert replay.session._last_filler in session_mod.FILLERS


def answers_the_bot(transcript):
    callee = [text for who, text in transcript if who == "callee"]
    if "Goodbye" in callee[-1]:
        return Turn(say="", dtmf="", answers={}, notes="", end_call=True, outcome="cannot_help")
    if "reference" in callee[-1]:
        return "I don't have one, it's a general question.", ""
    return "", ""


async def test_no_goodbye_after_a_recording_has_said_its_own(tmp_path):
    """The families line said "All our service officers are busy... Goodbye" and hung
    up. The agent then took a turn to say "Thanks, bye!" into a closed line."""
    replay = Replay(tmp_path, answers_the_bot, model_seconds=0.05)
    await replay.run([
        (0.1, "Welcome to Services Australia. You have called the Centrelink families and parents line. Please "
              "tell me your customer reference or access number if you have one.", 12.0),
        (0.5, "All our service officers are currently busy at this time.", 4.0),
        (0.2, "Thank you for calling.", 1.5),
        (0.2, "Goodbye.", 1.0),
    ], then=3.5)
    assert replay.spoken() == ["I don't have one, it's a general question."]
    assert replay.session.call.outcome == "cannot_help"


def test_a_note_the_model_keeps_rewriting_is_kept_once():
    """The screener's notes for one callback, as the model wrote them turn by turn."""
    first = "Motel says Darek made a room inquiry; Darek's confirmation not given by assistant."
    dates = "Caller asked for the booking dates; assistant has no booking details and did not confirm any dates."
    notes: list[str] = []
    for note in (first, dates, f"{first} {dates}", first, "", f"{first} {dates} Call the landline any time."):
        session_mod.add_note(notes, note)
    assert notes == [f"{first} {dates} Call the landline any time."]
    session_mod.add_note(notes, "Asked for an email address.")
    assert len(notes) == 2


FAMILIES_QUEUE = [
    (0.1, "We are experiencing high demand for our service officers. Your expected wait time is 10 minutes. "
          "Please hold.", 8.0),
    (0.2, "Music", 1.0),
    (0.2, "We do not tolerate misuse of Services Australia systems and services to deliberately cause harm or "
          "have power and control over other people.", 9.0),
    (0.2, "Thank you.", 1.0),
]


def silent(transcript) -> tuple[str, str]:
    return "", ""


async def test_a_short_announcement_after_queue_music_is_not_a_pickup(tmp_path):
    """1 December, the families line: five minutes into the queue, after music that
    Whisper captioned "Thank you.", an announcement began "Scammers are pretending
    to be from myGov." A short line straight after hold music was taken for a person
    picking up, and the opening line went to the recording."""
    replay = Replay(tmp_path, silent)
    await replay.run(FAMILIES_QUEUE + [(0.2, "Scammers are pretending to be from myGov.", 3.0)])
    assert replay.spoken() == []
    assert replay.model.saw[-1] == "Scammers are pretending to be from myGov."  # the model was asked


async def test_a_person_with_a_clear_cue_is_still_answered_at_once_in_that_queue(tmp_path):
    replay = Replay(tmp_path, silent)
    await replay.run(FAMILIES_QUEUE + [(0.2, "Hello, can you hear me?", 2.0)])
    assert replay.spoken() == [OPENING]


async def test_a_short_line_after_tones_in_a_silent_queue_is_still_a_pickup(tmp_path):
    replay = Replay(tmp_path, silent)
    await replay.run([(0.1, "Okay, transferring you now, please hold.", 3.0), (0.2, "Beep.", 0.5),
                      (0.2, "Beep.  Beep.", 1.0), (0.2, "Hi, we're with Riverside.", 2.0)])
    assert replay.spoken() == [OPENING]


def test_asking_for_the_customer_is_handled_like_refusing_an_ai():
    """The officer said "Can I speak with the customer?" and the agent answered that
    there was no customer, then asked the same question twice more. The brief now
    treats it as a refusal: say who we are, ask whether it's policy, ask how to go
    about it."""
    from phone_agent.dialog import SYSTEM_PROMPT
    rule = next(line for line in SYSTEM_PROMPT.split("\n- ") if line.startswith("If they won't talk to you"))
    assert "can I speak with the customer?" in rule
    assert "Never say there is no customer" in rule
    assert "official policy" in rule and "where it's published" in rule
    assert "general information, not about anyone's account" in rule
    assert 'outcome "declined"' in rule
    assert "which number can {owner} ring to be answered by a person" in rule
    assert "instead of the machine" in rule


async def test_the_model_is_told_how_long_a_long_call_has_run(tmp_path):
    """After a queue it may have to say how long it has been dealing with their machine."""
    replay = Replay(tmp_path, silent)
    assert replay.session._call_length() == ""
    replay.session.call.started = time.time() - 14 * 60 - 5
    assert replay.session._call_length() == " The call has been running for 14 minutes."


async def test_hold_music_captions_are_recorded_once_per_run(tmp_path):
    """An hour in the families queue left about 250 "Thank you." lines in the
    transcript: Whisper's caption for the music. A run of them is kept as one."""
    replay = Replay(tmp_path, silent)
    music = [(0.05, text, 1.0) for text in ["Thank you.", "Thank you.", "you", "Thank you."]]
    transcript = await replay.run(FAMILIES_QUEUE[:1] + music + [
        (0.05, "The easiest way to manage your Centrelink information is online.", 4.0)] + music + [
        (0.2, "Hello, can you hear me?", 2.0)])
    assert [text for who, text in transcript if who == "callee"][1:] == [
        "Thank you.", "The easiest way to manage your Centrelink information is online.", "Thank you.",
        "Hello, can you hear me?"]
    assert replay.spoken() == [OPENING]


def test_thank_you_for_your_call_opens_a_recording():
    """The families line, too busy to queue anyone: "Thank you for your call." and
    then "...we are unable to take your call." The short first line was taken for
    a person's greeting and the opening line went to the recording, twice."""
    from phone_agent.session import person_greeting, recorded_greeting
    assert not person_greeting("Thank you for your call.", 1.5)
    assert recorded_greeting("Thank you for your call.")
    assert not person_greeting("Sorry, we are unable to take your call.", 3.0)


NOBLE_VOICEMAIL = ("You have reached Noble Tours Australia. Please leave a message and we'll get back to you "
                   "as soon as possible. Thank you.")


def hangs_up_on_voicemail(transcript) -> Turn:
    return Turn(say="", dtmf="", answers={}, notes="", end_call=True, outcome="voicemail")


async def test_a_voicemail_greeting_goes_to_the_model_and_ends_the_call(tmp_path):
    """4 December, a tour operator's mobile: the greeting was taken for a recording
    with more to come, the beep kept the call "on hold", and the agent stayed
    silent on their voicemail for four minutes until the hold limit ran out."""
    replay = Replay(tmp_path, hangs_up_on_voicemail)
    await replay.run([(0.1, NOBLE_VOICEMAIL, 8.0), (0.3, "Beep.", 0.5)])
    assert replay.spoken() == []
    assert "voicemail greeting" in replay.model.events[0]
    assert replay.session.call.outcome == "voicemail"


async def test_quiet_after_a_voicemail_greeting_ends_the_call_without_the_model(tmp_path, monkeypatch):
    monkeypatch.setattr(session_mod, "LISTEN_SECONDS", 0.3)
    replay = Replay(tmp_path, silent)  # the model says nothing and doesn't end the call
    await replay.run([(0.1, NOBLE_VOICEMAIL, 8.0), (0.2, "Beep.", 0.5)], then=1.0)
    assert replay.spoken() == []
    assert replay.session.call.outcome == "voicemail"


async def test_a_voicemail_greeting_after_a_recorded_welcome(tmp_path):
    replay = Replay(tmp_path, hangs_up_on_voicemail)
    await replay.run([(0.1, "Welcome to Riverside Holiday Park.", 3.0),
                      (0.2, "We can't take your call right now. Please leave your name and number after the tone.", 6.0)])
    assert replay.spoken() == []
    assert replay.session.call.outcome == "voicemail"


def test_what_counts_as_a_voicemail_greeting():
    assert voicemail_greeting(NOBLE_VOICEMAIL)
    assert voicemail_greeting("Hi, you've reached Sam's voicemail.")
    assert voicemail_greeting("The person you are calling is not available. Please record your message after the tone.")
    # a menu wants a key, and a person offering to take a message asks
    assert not voicemail_greeting("To leave a message, press 2.")
    assert not voicemail_greeting("He's out at the moment, would you like to leave a message?")
    assert not voicemail_greeting("Thank you for calling. Your call is important to us.")


def test_the_note_on_a_call_that_never_connected():
    assert how_it_ended(45.2, 45) == "Rang for 45 seconds with no answer."
    early = how_it_ended(22.4, 45)
    assert "after 22 seconds" in early and "rejected by the network" in early
