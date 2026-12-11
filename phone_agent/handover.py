# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Darek Margas. See NOTICE.
"""Bringing the owner into a call the agent is on.

The callee asks for the account holder, or won't talk to an AI. The agent
says "one moment", puts them on hold, rings the owner on a second line and
tells them privately who is waiting and why. The owner says "put me through",
"try harder" or "tell them ...". If the owner joins, the agent stays on,
silent until the owner speaks to it by name.

The two lines are never bridged on the PBX. Each is its own AudioSocket
connection, and the conference is mixed here: the callee hears the owner plus
the agent, the owner hears the callee plus the agent. That keeps the two
voices on separate streams for the whole call, which is what the rules rest
on: a request is something heard on the owner's line. Nothing said on the
callee's line can trigger the agent, whatever name it uses, because who
spoke is known from the connection and never from the words.

The price is that the audio passes through this process. If the agent stops,
the conference ends.
"""

import asyncio
import logging
import re
import time
from collections import deque
from typing import TYPE_CHECKING, Any

import numpy as np
import soxr

from . import audiosocket as ass
from .vad import Segmenter

if TYPE_CHECKING:
    from .session import CallSession

log = logging.getLogger(__name__)

HANGUP = object()
JOINING = object()  # the briefing ended with the owner joining
MAX_ATTEMPTS = 2  # times one call may ring the owner
BRIEFING_QUIET_SECONDS = 20  # the owner answered and says nothing: ask once more, then give up
BRIEFING_MAX_SECONDS = 120  # the callee is on hold all this time
RELAY_MAX_FRAMES = 10  # 200 ms: audio waiting to cross to the other line; older is dropped
OWNER_END_OF_SPEECH_MS = 700
ADDRESSED_END_OF_SPEECH_MS = 450  # not used by the segmenter yet; see docs/handover.md
ECHO_SECONDS = 2.5  # a line on the owner's side this close to the same words on the callee's is their speaker
ECHO_SETTLE_SECONDS = 1.0  # wait this long at most for the callee's side of an overlap to finish, before acting
CALLEE_LINES_AT_ONCE = 3  # of the callee's waiting lines, written down before one of the owner's is acted on
STALE_SECONDS = 15  # a request that waited this long behind slow speech or model calls is written down, not acted on
NAME_WORDS = 3  # the name counts within this many words of the start or end of what was said

# What the model is told when the call goes back to it. {owner} is filled in.
NO_ANSWER = (
    "You put the callee on hold and rang {owner}, who didn't answer. The callee is back on the line with you. "
    "Tell them {owner} isn't available right now and ask whether you may continue. Don't offer to bring "
    "{owner} in again unless they insist."
)
NO_DECISION = (
    "You put the callee on hold and rang {owner}, who answered but gave no clear answer and is no longer on the "
    "line. The callee is back with you. Tell them {owner} isn't available right now and ask whether you may continue."
)
GONE_BEFORE_JOINING = (
    "You put the callee on hold and rang {owner}, who agreed to join and then hung up before being connected. "
    "The callee is back with you and has not heard {owner}. Tell them {owner} isn't available right now and ask "
    "whether you may continue."
)
TRY_HARDER = (
    "You put the callee on hold and asked {owner} privately. {owner} won't join the call and wants you to carry "
    "on yourself. The callee is back on the line with you. Tell them {owner} isn't available and carry on: "
    "what {owner} said to you privately is at the end of the conversation."
)
TELL_THEM = (
    "You put the callee on hold and asked {owner} privately. {owner} won't join, and told you what to say: "
    "\"{message}\". The callee is back on the line with you. Pass that on in your own words, then carry on."
)
OWNER_LEFT = (
    "{owner} joined the call, spoke with the callee, and has now left. What was said is in the conversation. "
    "Lines marked {owner} are {owner}'s own words: follow what {owner} asked of you there, and what {owner} "
    "allowed you to share applies for the rest of this call. The callee is alone with you again. If they refused "
    "to talk to you earlier, ask once whether it's alright to finish this with you; if they refuse again, end "
    "the call with outcome \"declined\". Otherwise carry on with what is still open."
)
# Said to the person on hold, between the notes, so they know someone is still coming.
HOLD_LINE = "Still getting {owner} for you. Thanks for holding."
HOLD_LINE_EVERY = 5  # in four-second rounds of the hold tone: every 20 seconds
JOINED_LINE = "{owner}'s on the line now. I'll stay on to help."
PRIVATE = "[privately] "
LEFT_MARK = "[the assistant stopped listening at {owner}'s request; it only carries the audio from here]"


def spoken_words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9']+", (text or "").lower())


def addressed(text: str, names: tuple[str, ...]) -> bool:
    """Was the agent spoken to by name? The name has to be near the start or
    the end of what was said ("Jenny, what was the excess?", "what was it,
    Jenny?"). In the middle of a sentence it is a mention, not a request."""
    words = spoken_words(text)
    if not words:
        return False
    wanted = {w for name in names for w in spoken_words(name)}
    edge = words[:NAME_WORDS] + words[-NAME_WORDS:]
    return any(w in wanted for w in edge)


def plain(text: str) -> str:
    return (text or "").replace("\u2019", "'")  # Whisper writes don\u2019t as often as don't


# The whole of what was said, once the words in LEAD and TAIL are taken off its
# ends. Not a search: "before you put me through, tell me who is calling" has
# the phrase in it and is no yes, and "before you leave the call, tell me the
# price" is not the agent being sent away.
ASKING = r"((you can|you may|go ahead and|go ahead|just|please|can you|could you|would you) )*"
LEAVE = re.compile(ASKING + r"((leave|drop off|get off|hang up on) (the|this) (call|line|conversation)"
                   r"|leave us( to it| alone)?)( right now| now)?")
QUIET = re.compile(ASKING + r"((stay |be |keep )?quiet|stop talking|not now)"
                   r"( for (a|one) (moment|second|minute|sec|bit))?( right now| now)?")
JOIN = re.compile(r"((you can|go ahead and|go ahead|just|please) )*"
                  r"(put me (through|on)|connect me|patch me( in| through)?|bring me in"
                  r"|i'?ll (take|join|talk|speak)( (it|in|the call|to them|with them|to him|to her))?)"
                  r"( right now| now)?")
HARDER = re.compile(r"((you|just|please) )*"
                    r"(try harder|(carry|keep) on( yourself)?|keep trying|handle it( yourself)?|i can'?t (talk|join))"
                    r"( right now| now)?")
LEAD = {"yes", "yeah", "yep", "ok", "okay", "sure", "right", "alright", "fine", "no", "nah", "well", "so", "and",
        "then", "please", "sorry"}
TAIL = {"please", "thanks", "thank", "you", "then", "ok", "okay", "sorry"}


def core(text: str, names: tuple[str, ...] = ()) -> str:
    """What was said without the politeness and the agent's name at its ends."""
    words = spoken_words(plain(text))
    called = {w for name in names for w in spoken_words(name)}
    while words and (words[0] in LEAD or words[0] in called):
        words.pop(0)
    while words and (words[-1] in TAIL or words[-1] in called):
        words.pop()
    return " ".join(words)


def command(text: str, names: tuple[str, ...]) -> str | None:
    """Commands handled here, before any model: "leave" (the agent stops
    listening) and "quiet". Only when the agent was addressed by name, and only
    when the command is all that was said. "Let me drop off" is the owner
    leaving, the opposite; "don't leave the call" and "before you leave the
    call, tell me the price" have the words in them. All go to the model."""
    if not addressed(text, names):
        return None
    said = core(text, names)
    if LEAVE.fullmatch(said):
        return "leave"
    return "quiet" if QUIET.fullmatch(said) else None


def quick_decision(text: str, names: tuple[str, ...] = ()) -> str | None:
    """The owner's answer when it is one of the stock phrases and nothing else.
    Anything else goes to the model: a condition, a question, a negation, two
    phrases at once. Joining puts the owner's voice in front of the callee, so
    a doubt is not a yes. names: the agent's, which may open or close the line."""
    if "?" in text:
        return None  # "Put me through?" is asking, and the words alone don't show it
    said = core(text, names)
    if JOIN.fullmatch(said):
        return "join"
    return "try_harder" if HARDER.fullmatch(said) else None


def same_words(a: str, b: str, share: float = 0.7) -> bool:
    """Most of a's words are in b: the owner's phone picking up the other line
    from its speaker. Two words ("Jenny, quiet") have to be there both. One
    word is never called an echo: "yes" is on every line.

    This keeps the callee's words from being acted on when they come back on
    the owner's line. It lowers the odds; it proves nothing about who spoke.
    What says who spoke is the connection the audio came in on."""
    words, other = spoken_words(a), set(spoken_words(b))
    if len(words) < 2:
        return False
    found = sum(w in other for w in words)
    return found == len(words) if len(words) == 2 else found / len(words) >= share


def stale(began: float, pcm: bytes, rate: int, now: float | None = None) -> bool:
    """Was this said too long ago to act on? Counted from when the speaker finished."""
    ended = began + len(pcm) / (rate * 2)
    return (now or time.time()) - ended > STALE_SECONDS


def mix(a: bytes, b: bytes | None) -> bytes:
    if not b:
        return a
    total = np.frombuffer(a, dtype=np.int16).astype(np.int32) + np.frombuffer(b, dtype=np.int16)
    return np.clip(total, -32768, 32767).astype(np.int16).tobytes()


def hold_tone(rate: int) -> list[bytes]:
    """Four seconds, to loop: two soft notes, then quiet. Enough to tell the
    person on hold that the line is alive. Not music: nothing to license."""
    def note(hz: float, seconds: float = 0.22) -> np.ndarray:
        t = np.arange(int(rate * seconds)) / rate
        fade = np.minimum(1, np.minimum(t, seconds - t) / 0.04)
        return 1400 * np.sin(2 * np.pi * hz * t) * fade

    quiet = np.zeros(int(rate * 0.08))
    sound = np.concatenate([note(523.25), quiet, note(659.25)])
    loop = np.concatenate([sound, np.zeros(rate * 4 - len(sound))]).astype(np.int16).tobytes()
    return ass.split_frames(loop, rate)


def hold_loop(rate: int, spoken: bytes) -> list[bytes]:
    """The hold tone a few times over, then the spoken line in place of the
    notes, with a second of quiet either side of it."""
    quiet = bytes(2 * rate)  # one second of 16-bit samples
    return hold_tone(rate) * HOLD_LINE_EVERY + ass.split_frames(quiet + spoken + quiet, rate)


class Relay:
    """Audio on its way from one line to the other, cut into frames. Bounded:
    if the far side reads slowly the oldest audio is dropped, so the delay
    between the two people never grows."""

    def __init__(self, frame_bytes: int):
        self.frame_bytes = frame_bytes
        self.buf = bytearray()

    def push(self, pcm: bytes) -> None:
        self.buf += pcm
        extra = len(self.buf) - RELAY_MAX_FRAMES * self.frame_bytes
        if extra > 0:
            del self.buf[: -(-extra // self.frame_bytes) * self.frame_bytes]  # whole frames

    def pop(self) -> bytes | None:
        if len(self.buf) < self.frame_bytes:
            return None
        frame = bytes(self.buf[: self.frame_bytes])
        del self.buf[: self.frame_bytes]
        return frame

    def clear(self) -> None:
        self.buf.clear()


class OwnerLeg:
    """The owner's line: its own connection, its own voice detector, its own
    queue of what was said. Lines heard here are the only requests."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, rate: int, channel_id: str,
                 heard: asyncio.Queue, on_speech_start=None):
        self.reader, self.writer, self.rate, self.channel_id = reader, writer, rate, channel_id
        self.frame_bytes = ass.frame_bytes(rate)
        self.silence = bytes(self.frame_bytes)
        self.out_kind = ass.RATE_KINDS[rate]
        self.segmenter = Segmenter(rate=rate, end_ms=OWNER_END_OF_SPEECH_MS)
        self.heard = heard  # ("owner", pcm | HANGUP, began)
        self.on_speech_start = on_speech_start
        self.frames: deque[bytes] = deque()  # the agent's speech, for the owner
        self.from_callee = Relay(self.frame_bytes)  # the callee's voice, for the owner
        self.to_callee = Relay(self.frame_bytes)  # the owner's voice, for the callee
        self.joined = False  # in the conference: audio crosses both ways
        self.listening = True  # False once told to leave: audio still crosses, nothing is segmented or kept
        self.gone = False
        self._ended = False
        self._drained = asyncio.Event()
        self._drained.set()
        self._in_rate: int | None = None
        self._resampler: soxr.ResampleStream | None = None
        self._audio_clock = time.monotonic()
        self._began = 0.0
        self._tasks = [asyncio.create_task(self._read_loop()), asyncio.create_task(self._send_loop())]

    def say(self, pcm: bytes) -> None:
        self.frames.extend(ass.split_frames(pcm, self.rate))
        self._drained.clear()

    def stop_speaking(self) -> None:
        self.frames.clear()

    async def wait_said(self, timeout: float) -> None:
        try:
            await asyncio.wait_for(self._drained.wait(), timeout)
        except TimeoutError:
            pass

    def _end(self) -> None:
        """The line is gone, whichever direction noticed first. Once."""
        if self._ended:
            return
        self._ended = True
        self.gone = True
        self.joined = False
        self.to_callee.clear()
        self.heard.put_nowait(("owner", HANGUP, time.time()))

    def _feed(self, pcm: bytes) -> None:
        if not self.listening:
            return
        for event, utterance in self.segmenter.push(pcm):
            if event == "start":
                self._began = time.time() - self.segmenter.start_frames * ass.FRAME_MS / 1000
                if self.on_speech_start:
                    self.on_speech_start()
            else:
                self.heard.put_nowait(("owner", utterance, self._began))

    async def _read_loop(self) -> None:
        try:
            while True:
                kind, payload = await ass.read_message(self.reader)
                if kind in ass.AUDIO_RATES:
                    rate = ass.AUDIO_RATES[kind]
                    if rate != self._in_rate:
                        self._in_rate = rate
                        self._resampler = (soxr.ResampleStream(rate, self.rate, 1, dtype="int16")
                                           if rate != self.rate else None)
                    pcm = payload if self._resampler is None else self._resampler.resample_chunk(
                        np.frombuffer(payload, dtype=np.int16)).tobytes()
                    self._audio_clock = time.monotonic()
                    if self.joined:
                        self.to_callee.push(pcm)
                    self._feed(pcm)
                elif kind in (ass.KIND_HANGUP, ass.KIND_ERROR):
                    break
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            self._end()

    async def _send_loop(self) -> None:
        next_at = time.monotonic()
        try:
            while True:
                # Some paths send nothing while the far side is silent: count it
                # as silence so the owner's sentence still ends.
                missing = time.monotonic() - self._audio_clock
                if missing >= 0.1:
                    frames = int(missing / 0.02)
                    self._feed(self.silence * frames)
                    self._audio_clock += frames * 0.02
                if self.frames:
                    frame = self.frames.popleft()
                else:
                    self._drained.set()
                    frame = self.silence
                if self.joined:
                    frame = mix(frame, self.from_callee.pop())
                self.writer.write(ass.encode(self.out_kind, frame))
                await self.writer.drain()
                next_at += 0.02
                delay = next_at - time.monotonic()
                if delay > 0:
                    await asyncio.sleep(delay)
                else:
                    next_at = time.monotonic()
        except asyncio.CancelledError:
            pass
        except (ConnectionError, OSError):
            # We can't send to the owner any more. The read side may stay open for
            # a while: don't leave a conference where only one of them is heard.
            log.info("the owner's line stopped taking audio; ending that leg")
            self._end()

    async def close(self) -> None:
        self.joined = False
        self._ended = True  # closing it ourselves is not the owner hanging up
        for task in self._tasks:
            task.cancel()
        try:
            if not self.gone:
                self.writer.write(ass.encode(ass.KIND_HANGUP))
                await asyncio.wait_for(self.writer.drain(), 2)
        except Exception:
            pass
        self.writer.close()
        await asyncio.gather(*self._tasks, return_exceptions=True)


class Handover:
    """One attempt to bring the owner in. Runs inside the call's conversation,
    which waits for it. run() returns what to tell the model when the call is
    the agent's again, or None when the call has ended."""

    def __init__(self, session: "CallSession"):
        self.s = session
        self.call = session.call
        # The person on the second line: the owner, or whoever answers that phone for them.
        self.stand_in = getattr(session, "joins", "")
        self.owner = self.stand_in or session.call.owner
        self.more = {"joins": self.stand_in} if self.stand_in else {}
        self.names = session.agent_names
        from .session import split_sentences  # session imports this module
        self.split = split_sentences
        self.leg: OwnerLeg | None = None
        self.left = False  # the owner told the agent to leave: it only carries audio
        self._hold_line: asyncio.Task | None = None  # kept so the task isn't collected mid-flight
        self._callee_lines: deque[tuple[str, float, float]] = deque(maxlen=8)  # text, began, transcribed

    async def _add_hold_line(self) -> None:
        """Have the hold line spoken once and put it in the loop the callee
        hears. If speech synthesis is slow or down they keep the notes alone."""
        s = self.s
        try:
            parts = [await s._tts(part) for part in self.split(self._event(HOLD_LINE))]
        except Exception as exc:
            log.warning("call %s: no spoken line on hold, the tone only: %r", self.call.id, exc)
            return
        s._hold_tone = hold_loop(s.rate, b"".join(parts))

    def _event(self, text: str, **more: Any) -> str:
        return text.format(owner=self.owner, **more)

    async def run(self) -> str | None:
        s, call = self.s, self.call
        await s._wait_drained(timeout=15)  # "I'll bring Alex in, one moment."
        started = s.handover_started = time.monotonic()
        s._hold_tone_at = 0
        s.mode = "hold"
        call.add_transcript("agent", f"[put the callee on hold and rang {self.owner}]")
        if len(s._hold_tone) <= len(hold_tone(s.rate)):  # not made yet on this call
            self._hold_line = asyncio.create_task(self._add_hold_line())
        try:
            line = await s.bring_owner()
            if line is not None:
                # Before anything can return: the owner may answer in the same
                # moment the callee hangs up, and that line has to be closed and
                # its channel hung up by the finally below like any other.
                reader, writer, channel_id = line
                self.leg = s.owner_leg = OwnerLeg(reader, writer, s.rate, channel_id, s.side, self._speech_started)
            if s.hung_up:
                return self._callee_gone()
            if line is None:
                log.info("call %s: the owner didn't answer", call.id)
                call.notes.append(f"Rang {self.owner} to bring them in; no answer.")
                return self._event(NO_ANSWER)
            log.info("call %s: the owner answered; briefing", call.id)
            try:
                # A hard limit: the loop's own deadline is only looked at between
                # steps, and a slow speech or model call would stretch it.
                result = await asyncio.wait_for(self._briefing(), BRIEFING_MAX_SECONDS)
            except TimeoutError:
                log.warning("call %s: the briefing ran past %d s; back to the callee", call.id, BRIEFING_MAX_SECONDS)
                call.notes.append(f"Rang {self.owner} to bring them in; it took too long and was given up.")
                return self._callee_gone() if s.hung_up else self._event(NO_DECISION)
            return await self._conference() if result is JOINING else result
        finally:
            if self.leg is not None:
                await self.leg.close()
                await s.hang_up_leg(self.leg.channel_id)
            s.owner_leg = None
            if self.left:
                s.segmenter.reset()  # nothing was fed to it meanwhile; start clean
            s.mode = "call"
            s.handover_seconds += time.monotonic() - started
            while not s.side.empty():
                s.side.get_nowait()

    def _callee_gone(self) -> None:
        self.call.set_outcome(self.s._hangup_outcome())
        return None

    def _speech_started(self) -> None:
        """Someone spoke while the agent was speaking into the conference: it stops."""
        if self.s.mode == "conference":
            self.s._frames.clear()
            if self.leg:
                self.leg.stop_speaking()

    async def _next(self, timeout: float | None):
        """The next thing on either line: the callee hanging up before anything
        said, since the call is over and nothing should be transcribed first to
        find that out; then the owner's lines, in their order, the owner's own
        hang-up after what they said. (who, pcm | HANGUP, began) or None."""
        s = self.s
        waiting = []
        try:
            waiting.append(await asyncio.wait_for(s.side.get(), timeout))
        except TimeoutError:
            return None
        while not s.side.empty():
            waiting.append(s.side.get_nowait())
        waiting.sort(key=lambda item: 0 if item[0] == "callee" and item[1] is HANGUP  # stable
                     else 1 if item[0] == "owner" else 2)
        for item in waiting[1:]:
            s.side.put_nowait(item)
        return waiting[0]

    async def _say_to_owner(self, text: str) -> None:
        self.call.add_transcript("agent", f"[privately to {self.owner}] {text}")
        for sentence in self.split(text):
            self.leg.say(await self.s._tts(sentence))

    async def _callee_line(self, pcm: bytes, began: float) -> None:
        """What the callee says while on hold or in the conference: written down, never acted on."""
        text = (await self.s._stt(pcm)).strip()
        if text and not same_words(text, self.s._speaking_line):
            self.call.add_transcript("callee", text, at=began)
            self._callee_lines.append((text, began, time.time()))

    async def _callee_lines_first(self, began: float) -> None:
        """Before an owner's line is acted on: if the callee was speaking at about
        the same time, have their side written down first. The owner's phone on
        speaker sends the callee's words back on the owner's line, and that copy
        can arrive first. Without the original to compare with it would count
        as the owner's own request.

        Bounded: what is waiting now, a few lines of it, and none at all once
        either side has hung up. Each line is a request to Whisper, and a
        hang-up must not sit behind a row of them."""
        s = self.s
        if not (s.segmenter.in_speech or abs(s._speech_began - began) < ECHO_SECONDS):
            return
        until = time.monotonic() + ECHO_SETTLE_SECONDS
        while s.segmenter.in_speech and not s.hung_up and time.monotonic() < until:
            await asyncio.sleep(0.02)
        waiting = self._take_waiting()
        hung_up = any(item[1] is HANGUP for item in waiting)
        kept, written = [], 0
        for item in waiting:
            if item[0] == "callee" and not hung_up and not s.hung_up and written < CALLEE_LINES_AT_ONCE:
                written += 1
                await self._callee_line(item[1], item[2])
            else:
                kept.append(item)
        for item in kept + self._take_waiting():  # what came in meanwhile stays behind what was there
            s.side.put_nowait(item)

    def _take_waiting(self) -> list:
        waiting = []
        while not self.s.side.empty():
            waiting.append(self.s.side.get_nowait())
        return waiting

    def _owner_spoke_again(self) -> bool:
        """Is a newer line of the owner's waiting? Looked at, and left where it was."""
        waiting = self._take_waiting()
        for item in waiting:
            self.s.side.put_nowait(item)
        return any(who == "owner" and pcm is not HANGUP for who, pcm, _ in waiting)

    def _is_echo(self, text: str, began: float) -> bool:
        return any(at - ECHO_SECONDS < began < done + ECHO_SECONDS and same_words(text, said)
                   for said, at, done in self._callee_lines) or same_words(text, self.s._speaking_line)

    async def _briefing(self):
        s, call, leg = self.s, self.call, self.leg
        deadline = time.monotonic() + BRIEFING_MAX_SECONDS
        # The first words don't wait for a model: who is on hold.
        await self._say_to_owner((f"Hi {self.owner}, it's {call.owner}'s assistant. " if self.stand_in else f"Hi {self.owner}, it's your assistant. ")
                                 + f"I have {call.brief.callee} on hold.")
        reply = await s.dialog.briefing_turn(call.brief, list(call.transcript), dict(call.answers), list(call.notes), **self.more)
        await self._say_to_owner(reply["say"])
        quiet = 0
        while time.monotonic() < deadline:
            item = await self._next(BRIEFING_QUIET_SECONDS)
            if item is None:
                quiet += 1
                if quiet > 1:
                    break
                await self._say_to_owner("Shall I put you through, keep trying myself, or pass something on?")
                continue
            who, pcm, began = item
            if pcm is HANGUP:
                if who == "callee":
                    return self._callee_gone()
                break  # the owner hung up without deciding
            if who == "callee":
                await self._callee_line(pcm, began)
                continue
            text = (await s._stt(pcm)).strip()
            if not text:
                continue
            quiet = 0
            call.add_transcript("owner", PRIVATE + text, at=began)
            decision, message = quick_decision(text, self.names), ""
            if decision is None:
                reply = await s.dialog.briefing_turn(call.brief, list(call.transcript), dict(call.answers),
                                                     list(call.notes), heard=text, **self.more)
                decision, message = reply["decision"], reply["message"].strip()
                # The model took its time. Whoever hung up meanwhile decides it.
                if s.hung_up:
                    return self._callee_gone()
                if leg.gone:
                    break
                # The owner said something else while it thought ("actually,
                # don't connect me"). That is what counts, and it is next.
                # Also while they are still saying it: the callee is on hold, so
                # sound on this line is the owner and nobody else.
                if stale(began, pcm, s.rate) or self._owner_spoke_again() or leg.segmenter.in_speech:
                    log.info("call %s: the owner spoke again before a decision was read; the newer line decides",
                             call.id)
                    continue
            if decision == "join":
                return JOINING
            if decision == "try_harder":
                call.notes.append(f"{self.owner} was asked and wanted the assistant to carry on.")
                return self._event(TRY_HARDER)
            if decision == "tell_them" and message:
                call.notes.append(f"{self.owner} was asked and said to tell them: {message}")
                return self._event(TELL_THEM, message=message)
            await self._say_to_owner(reply["say"] or "Sorry, shall I put you through, or carry on myself?")
        call.notes.append(f"Rang {self.owner} to bring them in; they answered but didn't decide.")
        return self._event(NO_DECISION)

    async def _say_to_both(self, text: str) -> None:
        s = self.s
        s.call.add_transcript("agent", text)
        s._speaking_line = text
        for sentence in self.split(text):
            pcm = await s._tts(sentence)
            s._frames.extend(ass.split_frames(pcm, s.rate))
            s._drained.clear()
            self.leg.say(pcm)

    async def _conference(self) -> str | None:
        s, call, leg = self.s, self.call, self.leg
        await leg.wait_said(10)
        # Up to ten seconds went by. Nobody is announced to a line that has gone.
        if s.hung_up:
            return self._callee_gone()
        if leg.gone:
            log.info("call %s: the owner hung up before being connected", call.id)
            call.notes.append(f"{self.owner} agreed to join and hung up before being connected.")
            return self._event(GONE_BEFORE_JOINING)
        log.info("call %s: the owner joined the call", call.id)
        call.notes.append(f"{self.owner} joined the call.")
        s._frames.clear()
        s.mode = "conference"
        leg.joined = True
        await self._say_to_both(self._event(JOINED_LINE))
        while True:
            who, pcm, began = await self._next(None)
            if pcm is HANGUP:
                if who == "callee":
                    # They finished it between themselves: nothing left for the agent to do.
                    call.set_outcome("handed_over")
                    return None
                log.info("call %s: the owner left the call", call.id)
                call.notes.append(f"{self.owner} left the call; the assistant carried on.")
                return self._event(OWNER_LEFT)
            if self.left:
                continue  # audio still crosses; nothing is written down or answered
            if who == "callee":
                await self._callee_line(pcm, began)
                continue
            await self._callee_lines_first(began)
            if s.hung_up:
                continue  # the callee has gone: their hang-up is next in line
            text = (await s._stt(pcm)).strip()
            if not text:
                continue
            if self._is_echo(text, began):
                log.info("call %s: the owner's line carried the other side's words; ignored", call.id)
                continue
            call.add_transcript("owner", text, at=began)
            if stale(began, pcm, s.rate):
                log.info("call %s: an owner's line waited too long to act on; written down only", call.id)
                continue
            order = command(text, self.names)
            if order == "leave":
                await self._say_to_both("Okay, I'll leave you to it.")
                await s._wait_drained(timeout=5)
                call.add_transcript("agent", self._event(LEFT_MARK))
                self.left = True
                leg.listening = False  # from here both lines are only carried across
                # Half a sentence caught before this point would otherwise be
                # finished and handed on when the agent listens again.
                leg.segmenter.reset()
                s.segmenter.reset()
                continue
            if order == "quiet":
                self._speech_started()
                continue
            if not addressed(text, self.names) or s.hung_up or leg.gone:
                continue  # whoever hung up: that is next in line, and no model is asked first
            reply = await s.dialog.conference_turn(call.brief, list(call.transcript), dict(call.answers),
                                                   list(call.notes), request=text, **self.more)
            # The answer took a model call. Look again before acting on it: a
            # line that has gone, a request grown old, or the owner having said
            # something newer, which is what gets answered next.
            if s.hung_up or leg.gone:
                continue
            if stale(began, pcm, s.rate) or self._owner_spoke_again():
                log.info("call %s: the answer to an owner's request came too late to use; dropped", call.id)
                continue
            if reply["say"]:
                await self._say_to_both(reply["say"])
            if reply["owner_leaves"]:
                await s._wait_drained(timeout=15)
                call.notes.append(f"{self.owner} left the call; the assistant carried on.")
                return self._event(OWNER_LEFT)
