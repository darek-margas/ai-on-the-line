# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Darek Margas. See NOTICE.
"""One live conversation over an AudioSocket connection.

Three things run at once: a reader that feeds the callee's audio through VAD,
a sender that plays our speech at real-time pace, and the conversation loop
that turns utterances into transcripts, LLM turns and speech.
"""

import asyncio
import logging
import random
import re
import time
from collections import deque
from typing import TYPE_CHECKING

import numpy as np
import soxr

from . import audiosocket as ass
from . import handover
from . import dtmf
from .dialog import Dialog, Turn, says_goodbye
from .speech import Speech, SpeechTimeout
from .vad import Segmenter

if TYPE_CHECKING:
    from .calls import CallState

log = logging.getLogger(__name__)

HANGUP = object()
SUPERSEDED = object()  # a reply dropped because they carried on before it started
LISTEN_SECONDS = 10
SILENT_ANSWER_SECONDS = 5  # answered but nobody speaks: introduce ourselves
ECHO_OVERLAP = 0.6  # share of heard words that must be ours to count as echo
INTRO_PAUSE_SECONDS = 2.5  # quiet after our introduction before we just carry on
# After a recorded-sounding greeting ("Hi, welcome to Optus Sales."): this much
# quiet means a person said it and is waiting for us. Kept long enough not to
# land in a pause inside the recording: a person who waits soon says "Hello?",
# and that gets the opening at once.
GREETING_PAUSE_SECONDS = 5.0
# Extra wait when their sentence sounds unfinished: longer when it clearly trails
# off ("I think about...", "...and the"), shorter when Whisper just left out the
# full stop, which it often does on a complete sentence.
CONTINUE_SECONDS = 1.5
TRAILING_OFF_SECONDS = 2.5
UNBROKEN_CUTS = 2  # utterances in a row cut at the VAD's limit: music, not someone's sentence
MID_SENTENCE_MAX_SECONDS = 25  # longest we wait for a sentence they're in the middle of (VAD cuts at 20 s)
LONE_THANKS_SECONDS = 10.0  # a bare "Thank you." later than this after our question is Whisper hearing noise
AFTER_GOODBYE_SECONDS = 2.0  # listen after our goodbye before hanging up
# The conversation checks its time limit between turns. If a turn is stuck
# (a Whisper or Piper server that stopped answering, a slow LLM) the watchdog
# hangs up this long after the limit.
DEADLINE_GRACE_SECONDS = 30
THINKING_SECONDS = 20  # quiet after our question is them thinking, not a reason to re-ask
OVERLAP_MIN_SECONDS = 1.0  # speech starting with less than this of our line left is an answer
INBOUND_GREETING_DELAY_SECONDS = 0.5  # answering: pause before "Hi, you've reached..."
STALE_HELLO_SECONDS = 4.0  # a bare "hello?" this soon after we started talking is already answered
# Reply not ready this long after they spoke: say "Let me think." Never two turns
# in a row: a person says it now and then, not before every answer. With the
# reply streaming, real words usually start within 1-1.8 s; a filler at 1 s
# landed right where people carry on with their sentence.
FILLER_AFTER_SECONDS = 1.8
# Pre-rendered before dialing. Short, so the reply isn't held up behind them; no
# "Mm-hm.": Piper reads it almost letter by letter ("em-em-hm").
FILLERS = ["Let me think.", "Let me see.", "Hmm, let me see."]
# The model can hang (Ollama stuck, Claude overloaded) or fail outright (out of
# credit). Each attempt at a turn gets this long, so the callee never sits in
# dead air: after the first, a short "bear with me"; after the second, goodbye.
TURN_TIMEOUTS = (10.0, 8.0)
STREAMING_TURN_SECONDS = 30.0  # once words are coming out, the rest may take longer
# In a call, a stuck Whisper or Piper is dead air: give up sooner than the
# warm-up before dialling does (a cold Whisper can take 20 s there).
IN_CALL_STT_SECONDS = 12.0
IN_CALL_TTS_SECONDS = 10.0
HANGUP_DRAIN_SECONDS = 2.0  # a PBX that stops reading doesn't hold the call open
SETTLE_SECONDS = 5.0  # for cancelled tasks to finish before the call is handed back
BEAR_WITH_ME = "Sorry, bear with me a second."


def unavailable_line(owner: str, inbound: bool) -> str:
    """What the agent says when the model has gone. Pre-rendered with the
    opening, so it plays without the model."""
    if inbound:
        return ("Sorry, I'm having technical trouble and can't take your call properly right now. "
                "Please try again a bit later. Goodbye.")
    return ("Sorry, I've hit a technical problem on my end and can't carry on the call right now. "
            f"{owner} will try again later. Goodbye.")
END_OF_SPEECH_MS = 700  # pause that ends the callee's turn (550 split real sentences)
INTRO_EVENT = (
    "You've just said your introduction (the last 'You:' line) and they're quietly listening. "
    "Go straight into your first question as a continuation of it: no greeting, no 'thanks for "
    "picking up', no 'great'. For example: 'So, first: do you sell large outdoor pots?'"
)
MIN_UTTERANCE_MS = 300  # shorter blips are usually noise
# Speech has to last longer to count as an interruption while we're talking,
# so line echo of our own voice doesn't cut us off.
START_MS_IDLE = 120
START_MS_SPEAKING = 300
# Speech this long while we're paused is a real interruption, whatever it says.
BARGE_IN_CONFIRM_SECONDS = 1.5
# A sound that ended sooner is judged by what Whisper makes of it. If no verdict
# comes (Whisper is slow), carry on speaking rather than leave the line silent.
BARGE_IN_GIVE_UP_SECONDS = 5.0


HOW_ARE_YOU_REPLY = "I'm good, thanks for asking!"
# Their recorded announcement says the call is recorded: their machine tells us,
# we tell their machine (brief.recording_notice). Pre-rendered, no model turn,
# so it lands on their recording right after their own notice.
RECORDING_NOTICE = "This call is being recorded on our side as well."
HEARD_RECORDING_NOTICE = re.compile(r"\bcalls?\b[^.?!]{0,40}\brecorded\b|\brecording (this|your|the) call", re.I)
RECORDING_HINT = re.compile(
    r"\bpress\b|thank(s| you) for (calling|your call)|welcome to|your call is|unable to take your call|open until|opening hours|"
    r"please (hold|wait|stay)|voicemail|leave a message|not available|after the (tone|beep)",
    re.I,
)
PERSON_CUE = re.compile(
    r"\bspeaking\b(?! (?:to|with)\b)|^\W*hello\W*$|hello\?|how can i help|can i help|say (it|that) again|are you there|can you hear me|"
    r"anyone there|who'?s (this|calling)|good (morning|afternoon)|direct your call|how may i help|"
    r"(can|may) we help|how (i|we) (can|may) help|my name(?:'s| is)|"
    r"you(?:'re| are) (?:talking|speaking|through) (?:to|with)",
    re.I,
)
LONG_CALL_MINUTES = 3  # from here on the model is told the call's length
MENU_KEYS = re.compile(r"\bpress(ed)?\b|\bdial\b|\boption\b", re.I)
# Our own question that only asks for the go-ahead: "yeah" or "sure" answers it.
MAY_I_ASK = re.compile(
    r"\b(?:could|can|may|might) I (?:just )?(?:ask|check|run)\b|\bdo you have (?:a|one|two) (?:minute|moment|sec)"
    r"|\b(?:is|would) (?:this|now) (?:be )?a good time\b|\bright (?:place|person|number) to ask\b"
    r"|\b(?:is that|would that be) (?:ok|okay|all right|alright)\b",
    re.I,
)
BARE_HELLO = re.compile(r"^\W*(hello|hi|hey)\W*$", re.I)
HOW_ARE_YOU = re.compile(r"how are (you|ya)|how('s| is) it going|how('re| are) things|how you going", re.I)


ACKNOWLEDGEMENT = re.compile(
    r"^(?:(?:okay|ok|yeah|yep|yes|sure|mm+|mhm|uh[- ]?huh|right|go ahead|go on|alright|all right|fire away|shoot|"
    r"no worries|thanks|thank you|cheers|great|good|perfect|lovely|cool|"
    r"(?:it'?s|that'?s|all) (?:fine|good|ok|okay|all good))[\s,.!]*)+$",
    re.I,
)


# Only a reply that is nothing but a farewell closes the call after our goodbye.
# "Thanks, but before you go, the price excludes delivery" is not one.
FAREWELL_ONLY = re.compile(
    r"^(?:(?:ok(?:ay)?|alright|all right|yeah|yep|no worries|no problem|you too|and you|"
    r"thanks|thank you|thanks a lot|cheers|ta|bye|bye bye|goodbye|see ya|see you|take care|"
    r"have a (?:good|nice|great) (?:one|day|night|afternoon|evening|weekend)|you're welcome)[\s,.!]*)+$",
    re.I,
)
TRAILING_WORDS = set(
    "and or but so because which that who when if then to the a an of for with after before "
    "on in at as like my your our their is was are were".split()
)


# "Ah." / "Um." on its own: they're about to say something, not answering.
HESITATION = re.compile(r"^\W*(?:(?:ah+|um+|uh+|er+|erm|hmm+|well)[\s,.!?…]*)+$", re.I)


def asks_us(text: str) -> bool:
    """'You're looking for the manager or...': an open question to us, answer it."""
    return bool(re.search(r"\bor\s*(?:\.\.\.|…|\?)$", text.strip(), re.I))


def trails_off(text: str) -> bool:
    """'I could... I think about...' / 'a quote for the' / 'Ah.': clearly mid-thought."""
    text = text.strip()
    if HESITATION.match(text):
        return True
    words = re.findall(r"[a-z']+", text.lower())
    return text.endswith(("...", "…")) or (bool(words) and words[-1] in TRAILING_WORDS)


def sounds_unfinished(text: str) -> bool:
    """Whisper ends complete sentences with . ? or !; a trailing comma, no
    punctuation, or a dangling 'and'/'the' means they're still going."""
    text = text.strip()
    if not text or asks_us(text):
        return False
    if HESITATION.match(text):
        return True
    if text.endswith(("...", "…")) or not text.endswith((".", "?", "!")):
        return True
    words = re.findall(r"[a-z']+", text.lower())
    return bool(words) and words[-1] in TRAILING_WORDS


LISTENING = re.compile(
    r"^(?:(?:okay|ok|yeah|yep|sure|mm+|mhm|uh[- ]?huh|go ahead|go on|alright|all right|fire away|shoot)[\s,.!]*)+$",
    re.I,
)


def add_note(notes: list[str], note: str) -> None:
    """Keep a note unless we already have it. Some models restate their earlier
    notes with a sentence added each turn; the longer version replaces the ones
    it repeats, so a fact isn't listed five times."""
    note = note.strip()
    if not note or any(note in kept for kept in notes):
        return
    notes[:] = [kept for kept in notes if kept.strip() not in note]
    notes.append(note)


def is_listening(text: str) -> bool:
    """'Okay, go ahead.': they're waiting for us, not answering."""
    return bool(LISTENING.match(text.strip()))


# A bare thank-you right after our question: often Whisper's version of a short
# answer like "three". "That's fine" / "great" are real answers and don't count.
THANKS_ONLY = re.compile(r"^(?:(?:thanks|thank you|cheers)[\s,.!]*)+$", re.I)


def is_acknowledgement(text: str) -> bool:
    """'Okay, go ahead.' / 'Yeah, sure.': listening, not an answer."""
    return bool(ACKNOWLEDGEMENT.match(text.strip()))


def split_sentences(text: str) -> list[str]:
    """'Got it, thanks. Next one: what colour?' -> ['Got it, thanks.', 'Next one: what colour?']"""
    parts = [p.strip() for p in re.split(r"(?<=[.!?])\s+", text.strip())]
    return [p for p in parts if p] or [text]


def opening_lines(opening: str) -> list[str]:
    """The opening as-is, and with a reply to 'how are you' in front. Both are
    pre-rendered before dialing so a person answering hears us at once."""
    return [opening, f"{HOW_ARE_YOU_REPLY} {opening}"]


SOUND_WORDS = {"beep", "beeps", "bleep", "ring", "ringing", "rings", "music", "tone", "tones", "ding", "dong", "click", "buzz", "silence", "you"}


# Queue announcements, in the words Australian call centres use.
QUEUE_PHRASE = (
    r"your call is important|in the queue|you are (caller )?number \w+|(stay|remain) on the line|"
    r"all (of )?our [\w ]{0,30}?are (currently )?(busy|assisting|helping|on other calls|unavailable)|"
    r"answered in the order|next available|(estimated|expected|current) wait(ing)? time|"
    r"with you shortly|calls (may|are) (be )?(monitored|recorded)|apologi[sz]e for the (wait|delay)"
)
HOLD_PHRASE = re.compile(
    r"please (hold|wait)|\bhold (on|the line)\b|transferring|putting you through|connecting you|"
    r"one moment|just a moment|" + QUEUE_PHRASE,
    re.I,
)
# A repeated recording is only skipped when it's long enough to be sure, and
# never when it's a menu: a menu repeats because it wants an answer.
REPEAT_MIN_WORDS = 8
REPEAT_MATCH = 0.7
# Menus and voice bots that want an answer: a key, or a few spoken words
# ("So tell me in a few words, what's the reason for your call?").
MENU_WORDS = re.compile(
    r"\bpress\b|\boption\b|\bsay\b|\bdial\b|\benter\b|\bkey\b|\btell (me|us)\b|"
    r"\bin (just )?a few words\b|\breason for (your|the) call\b",
    re.I,
)


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9']+", text.lower())


def is_repeat(text: str, earlier: list[str]) -> bool:
    """A hold message playing again: most of these words, in order, were already
    heard. A person doesn't say the same long sentence twice word for word; a
    hold loop always does, though speech recognition may split it differently."""
    words = _words(text)
    if len(words) < REPEAT_MIN_WORDS or MENU_WORDS.search(text):
        return False
    history = [w for line in earlier for w in _words(line)]
    if len(history) < REPEAT_MIN_WORDS:
        return False
    # Count the words covered by three-word runs heard before. Runs, because
    # short common words match anywhere; any order, because the loop may be
    # picked up mid-message and split differently each time.
    seen = {tuple(history[i:i + 3]) for i in range(len(history) - 2)}
    covered = [False] * len(words)
    for i in range(len(words) - 2):
        if tuple(words[i:i + 3]) in seen:
            covered[i:i + 3] = [True] * 3
    return sum(covered) / len(words) >= REPEAT_MATCH


# Promotions played in a queue, often phrased as questions that aren't for us.
PROMO_PHRASE = re.compile(
    r"did you know (that )?(we|you can|our|now)|have you (seen|tried|heard about|checked out) our|"
    r"(visit|check out|download|try|find us on) (our|the) [\w ]{0,20}?(website|app|online)|"
    r"\bwhy not\b|don'?t forget (to|that)|(we|now) (now )?(also )?(sell|stock|offer) |"
    r"you can (now |also )+\w+|(new|latest|special|great) (offers?|deals?|range|products?)|"
    r"\b(go to|head to|visit) \w+\.(com|net|org)|terms and conditions apply",
    re.I,
)
# What Whisper writes for music it can't make out: these are hold music, not a person.
MUSIC_HALLUCINATION = re.compile(r"thanks? (you )?for watching|subtitles by|please subscribe|\[?music\]?", re.I)


# What Whisper makes of hold music, besides SOUND_WORDS: "Music Music Thank you.",
# "The The The The".
HOLD_NOISE_WORDS = SOUND_WORDS | {"thank", "thanks", "cheers", "the"}


def hold_noise(text: str) -> bool:
    """Whisper's captions for music in a queue: nothing a person said."""
    words = re.findall(r"[a-z0-9']+", text.lower())
    return (is_hold_sound(text) or bool(MUSIC_HALLUCINATION.fullmatch(text.strip(" .!")))
            or (bool(words) and all(w in HOLD_NOISE_WORDS for w in words)))


def runs_on(heard: list[str], cuts: int) -> bool:
    """Sound that isn't a sentence about to end: nothing but hold noise so far,
    or no pause for UNBROKEN_CUTS utterances the VAD had to cut (40 s)."""
    said = [h for h in heard if h]
    return cuts >= UNBROKEN_CUTS or (bool(said) and all(hold_noise(h) for h in said))


def is_hold_sound(text: str) -> bool:
    """'Beep. Beep.' / 'Music.' / '♪♪': Whisper's name for hold tones and music, not words."""
    if text.strip() and not re.search(r"[a-z0-9]", text, re.I):
        return True  # only symbols, e.g. "♪ ♪"
    words = re.findall(r"[a-z0-9']+", text.lower())
    return bool(words) and all(w in SOUND_WORDS for w in words)


RECORDING_MIN_WORDS = 15


def sounds_recorded(text: str) -> bool:
    """In a queue, a long polished line with no one introducing themselves is a
    recording. People pick up short: "Hello?", "Sam speaking", the business name.
    Menus are excluded: they want an answer."""
    return (len(_words(text)) >= RECORDING_MIN_WORDS and not PERSON_CUE.search(text)
            and not MENU_WORDS.search(text))


def is_promo(text: str) -> bool:
    """A recorded promotion ("Did you know we now sell tyres?"), with nothing in
    it that sounds like a person picking up."""
    return bool(PROMO_PHRASE.search(text)) and not PERSON_CUE.search(text)


def answered_after_menu(text: str) -> bool:
    """After our key press: a short phrase that isn't menu or hold-message talk
    is someone answering ("Whitegoods, Sam speaking", or a garbled store name)."""
    words = re.findall(r"[a-z0-9']+", text.lower())
    if not 1 <= len(words) <= 8 or THANKS_ONLY.match(text.strip()):
        return False
    if hold_noise(text):
        return False  # Whisper's name for a ringtone or hold music ("Beep.", "Music. Thank you."), not a person
    return not (RECORDING_HINT.search(text) or re.search(r"\b(press|option|hold|transfer|connecting|queue|menu)\b", text, re.I))


# A person coming off a queue introduces themselves: "this is Sherry from the
# sales team", "Ness speaking". A voice bot can too, but calls itself one.
SELF_INTRO = re.compile(
    r"\b[Tt]his is [A-Z][a-z]+|\bspeaking\b(?! (?:to|with)\b)|\bmy name(?:'s| is)\b"
    r"|\b[Yy]ou(?:'re| are) speaking (?:to|with) [A-Z][a-z]+"
)
BOT_WORDS = re.compile(r"virtual|automated|digital assistant|\bbot\b|recording", re.I)


def person_after_hold(text: str) -> bool:
    """A long greeting from a person who just picked up our queued call: they
    introduce themselves and offer help ("Good morning, welcome to Telstra, this
    is Sherry from the sales team, how may I help you today?")."""
    return bool(SELF_INTRO.search(text) and PERSON_CUE.search(text)) and not BOT_WORDS.search(text)


def person_greeting(text: str, seconds: float) -> bool:
    """Someone picked up: a short first utterance, or a longer reception-style
    greeting ("Good morning, Harvey Norman, Josh speaking, how may I direct your
    call?"), as long as it has no recording phrases."""
    if RECORDING_HINT.search(text):
        return False
    return seconds <= 4.0 or (seconds <= 10.0 and bool(PERSON_CUE.search(text)))


# A voicemail greeting: nobody is coming, and the beep after it starts their
# recording. "Press 2 to leave a message" is a menu and a person offering to take
# a message asks it as a question; neither counts.
VOICEMAIL_GREETING = re.compile(
    r"\bleave (?:us |me )?(?:a |your )(?:\w+ ){0,2}message|\bafter the (?:tone|beep)\b|\bat the tone\b|"
    r"\brecord your message|\bvoice ?mail\b|\bmessage ?bank\b",
    re.I,
)
VOICEMAIL_EVENT = (
    "This sounds like a voicemail greeting: nobody is on the line and the beep after it starts "
    "their recording. Follow the voicemail rule. If it is clearly something else (a menu, or a "
    "queue offering to take a message), carry on as usual."
)


def voicemail_greeting(text: str) -> bool:
    return bool(VOICEMAIL_GREETING.search(text)) and not (
        MENU_WORDS.search(text) or PERSON_CUE.search(text) or text.rstrip().endswith("?")
    )


def recorded_greeting(text: str) -> bool:
    """First words that sound like the start of a recording ("Hi, welcome to Optus
    Sales."): a privacy notice or a voice bot usually follows. Not a menu (that
    wants a key) and not a question (that wants an answer)."""
    return bool(RECORDING_HINT.search(text)) and not (
        PERSON_CUE.search(text) or MENU_WORDS.search(text) or text.rstrip().endswith("?")
    )


def asks_how_we_are(text: str) -> int:
    return 1 if HOW_ARE_YOU.search(text) else 0


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9']+", text.lower())


def is_echo(heard: str, our_line: str) -> bool:
    """Phone lines can return our own voice; speech recognition then 'hears'
    our words as the callee's. Treat it as echo when most of what was heard
    is words from the line we were saying at the time."""
    heard_words = _words(heard)
    ours = set(_words(our_line))
    if not heard_words or not ours:
        return False
    return sum(w in ours for w in heard_words) / len(heard_words) >= ECHO_OVERLAP


async def settle(tasks, what: str) -> None:
    """Wait for cancelled tasks to finish, up to SETTLE_SECONDS."""
    try:
        await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), SETTLE_SECONDS)
    except TimeoutError:
        log.warning("%s: tasks still running %.0f s after being cancelled", what, SETTLE_SECONDS)


class CallSession:
    def __init__(
        self,
        call: "CallState",
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        speech: Speech,
        dialog: Dialog,
        *,
        max_call_seconds: int,
        hold_timeout_seconds: int,
        barge_in: bool,
        send_dtmf=None,
        max_hold_seconds: int = 1800,
        bring_owner=None,
        joins: str = "",
        hang_up_leg=None,
        agent_names: tuple[str, ...] = (),
    ):
        self.call = call
        # Bringing the owner in (handover.py). bring_owner() rings them and
        # returns their line, or None; without it the call is ours alone.
        self.bring_owner = bring_owner
        # Who is rung, when that phone is answered by someone other than the
        # owner: named in the owner's place. "" when it is the owner.
        self.joins = joins
        self.hang_up_leg = hang_up_leg
        self.agent_names = agent_names
        self.mode = "call"  # "hold": the callee waits while we talk to the owner; "conference": all three
        self.owner_leg: handover.OwnerLeg | None = None
        self.side: asyncio.Queue = asyncio.Queue()  # what either line says while not in "call" mode
        self.owner_attempts = 0
        self.handover_seconds = 0.0  # not counted against the call's time limit
        self.handover_started = 0.0
        self._hold_tone: list[bytes] = []
        self._hold_tone_at = 0
        self.send_dtmf = send_dtmf  # real keypad events (AMI); in-band tones if None
        self.reader = reader
        self.writer = writer
        self.speech = speech
        self.dialog = dialog
        self.max_call_seconds = max_call_seconds
        self.hold_timeout_seconds = hold_timeout_seconds
        # Time on hold doesn't count against max_call_seconds; this caps it instead.
        self.max_hold_seconds = max_hold_seconds
        self._hold_started: float | None = None
        self._started = time.monotonic()  # reset when the call starts (run)
        self._held_seconds = 0.0
        # What they've said since we last spoke, to recognise a looping hold message.
        self._heard_since_we_spoke: list[str] = []
        # The call opened with a recorded-sounding greeting: wait a moment to see
        # whether the recording carries on or a person is waiting for us.
        self._greeting_pause = False
        # We heard a voicemail greeting and haven't spoken to anyone: if the model
        # doesn't end the call, the first quiet stretch does.
        self._voicemail = False
        self._notice_given = False  # our recording notice, said once to their machine
        self.barge_in = barge_in

        # Everything inside the session runs at the speech rate; Asterisk converts
        # to whatever codec the far end uses.
        self.rate = speech.rate
        self.frame_bytes = ass.frame_bytes(self.rate)
        self.silence = bytes(self.frame_bytes)
        self.out_kind = ass.RATE_KINDS[self.rate]
        self.segmenter = Segmenter(rate=self.rate, start_ms=START_MS_IDLE, end_ms=END_OF_SPEECH_MS)
        self.utterances: asyncio.Queue = asyncio.Queue()
        self.hung_up = False
        self._frames: deque[bytes] = deque()
        self._drained = asyncio.Event()
        self._drained.set()
        self._in_rate: int | None = None
        self._resampler: soxr.ResampleStream | None = None
        self._audio_clock = time.monotonic()  # how far the VAD has been fed
        # Barge-in: playback pauses when the callee seems to speak, and resumes
        # if it turns out to be noise (nothing transcribed).
        self._paused_at: float | None = None
        self._judging: set[asyncio.Task] = set()  # sounds that paused us, being transcribed
        self._unbroken = 0  # utterances in a row cut at the VAD's limit (see runs_on)
        self._interruptible = True
        self._speaking_line = ""  # what we're saying now (for the echo check)
        self._odd_byte = b""  # half a sample left over from the last audio message
        self._overlapped_line: str | None = None
        self._speech_began = 0.0  # time.time() the current utterance started
        self._heard_over_us = False
        self._cut = False  # the line we're saying was interrupted
        self._before: list[bool] = []  # per line heard this turn: said before our latest line began
        self._since_press: int | None = None  # callee lines heard since our key press; None: we've spoken since
        self._last_heard = ""  # their latest line, if we haven't spoken since
        self._queue_lines = 0  # lines the queue has spoken to us before anyone heard our opening
        self._filler = False  # what's playing is only a "let me think"
        self._last_filler = ""
        self._filled_last_turn = False
        self._last_said_at = 0.0
        # Put on hold or being transferred: hold tones get no reply and no filler,
        # and the next person to speak gets our introduction at once.
        self._on_hold_flag = False
        self._farewell_said = False  # incoming calls: we said goodbye and wait for them to hang up
        self._streamed_at = 0.0  # when the current reply's first streamed sentence arrived
        self._streamed_out = False  # that sentence has been rendered and is playing
        # They often pause mid-thought ("...back in two weeks." ... "so I can't help
        # you."). If they carry on before our reply has started, it's dropped and
        # one reply covers everything they said.
        self._pending_turn: asyncio.Task | None = None
        self._superseded = False
        self._superseded_event: str | None = None

    async def run(self) -> None:
        self._started = time.monotonic()
        converse = asyncio.create_task(self._converse())
        tasks = [
            asyncio.create_task(self._read_loop()),
            asyncio.create_task(self._send_loop()),
            asyncio.create_task(self._gap_filler()),
            asyncio.create_task(self._watchdog(converse)),
            converse,
        ]
        try:
            await asyncio.wait([converse])
            if converse.cancelled():
                return  # the watchdog stopped it: hang up straight away
            converse.result()
            if not self.hung_up:
                await self._wait_drained(timeout=15)
        except Exception as exc:
            log.exception("call %s failed", self.call.id)
            self.call.error = repr(exc)
            await self._apologise()
        finally:
            try:
                if not self.hung_up:
                    self.writer.write(ass.encode(ass.KIND_HANGUP))
                    await asyncio.wait_for(self.writer.drain(), HANGUP_DRAIN_SECONDS)
            except Exception as exc:
                log.info("call %s: couldn't send the hangup: %r", self.call.id, exc)
            finally:
                tasks.extend(self._judging)
                for task in tasks:
                    task.cancel()
                self.writer.close()
                # After this the call is wrapped up and forgotten: nothing of
                # ours may still be running to change it.
                await settle(tasks, f"call {self.call.id}")

    async def _apologise(self) -> None:
        """Something broke mid-call (Whisper or Piper stopped answering): say the
        pre-rendered apology rather than cut them off without a word."""
        call = self.call
        call.set_outcome("technical_failure")
        if self.hung_up:
            return
        line = unavailable_line(call.owner, call.brief.direction == "inbound")
        try:
            # Cached since before the call; if it isn't, Piper gets a moment.
            parts = [await asyncio.wait_for(self.speech.synthesize(s), 3) for s in split_sentences(line)]
        except Exception as exc:
            log.warning("call %s: couldn't say the apology: %r", call.id, exc)
            return
        self._frames.clear()
        call.add_transcript("agent", line)
        self._speaking_line = line
        for pcm in parts:
            self._play(pcm, interruptible=False)
        await self._wait_drained(timeout=15)

    async def _stt(self, pcm: bytes) -> str:
        try:
            return await asyncio.wait_for(self.speech.transcribe(pcm), IN_CALL_STT_SECONDS)
        except TimeoutError:
            raise SpeechTimeout(f"speech recognition didn't answer in {IN_CALL_STT_SECONDS:.0f} s during the call")

    async def _tts(self, text: str) -> bytes:
        try:
            return await asyncio.wait_for(self.speech.synthesize(text), IN_CALL_TTS_SECONDS)
        except TimeoutError:
            raise SpeechTimeout(f"speech synthesis didn't answer in {IN_CALL_TTS_SECONDS:.0f} s during the call")

    # Conversation

    async def _watchdog(self, converse: asyncio.Task) -> None:
        """Ends the call when the owner hangs up on it (an incoming call has no
        channel of ours to hang up), or when it runs past its time limit
        and the conversation is stuck in a turn."""
        call = self.call
        while not converse.done():
            await asyncio.sleep(1)
            if call.cancel_requested:
                log.info("call %s: hung up by the owner", call.id)
            elif (self._on_hold and self._hold_started is not None
                  and time.monotonic() - self._hold_started > self.max_hold_seconds + DEADLINE_GRACE_SECONDS):
                log.warning("call %s: still on hold past the limit, hanging up", call.id)
                call.set_outcome("time_limit")
            elif (time.monotonic() - self._started - self._hold_credit()
                  > self.max_call_seconds + DEADLINE_GRACE_SECONDS):
                log.warning("call %s: past the time limit and stuck in a turn, hanging up", call.id)
                call.notes.append("Hung up at the time limit while waiting on speech or the LLM.")
                call.set_outcome("time_limit")
            else:
                continue
            converse.cancel()
            return

    async def _converse(self) -> None:
        call = self.call
        started = self._started

        inbound = call.brief.direction == "inbound"
        if inbound:
            # We picked up: greet (pre-rendered) after a short beat, like a person
            # lifting the receiver, then it's their turn.
            await asyncio.sleep(INBOUND_GREETING_DELAY_SECONDS)
            await self._say(call.brief.opening_line)
            first = None
        else:
            # Listen first. A person says "Flower Power, Jordan speaking"; a recorded
            # greeting or menu can talk for a long time. Introduce ourselves into
            # silence, or straight away (pre-rendered, no LLM) when a person answers;
            # otherwise the dialog decides (recording: wait, voice menu: answer it).
            first = await self._first_words()
            if first is HANGUP:
                call.set_outcome(self._hangup_outcome())
                return
            if first is None:
                await self._say(call.brief.opening_line)
                if await self._follow_intro():
                    return
            else:
                self.utterances.put_nowait(first)

        silent_for = 0
        answered = first is None
        pending_event = None
        while True:
            if self._on_hold and time.monotonic() - self._hold_started >= self.max_hold_seconds:
                log.info("call %s: on hold for %d s, giving up", call.id, self.max_hold_seconds)
                call.notes.append(f"Gave up after {self.max_hold_seconds // 60} minutes on hold.")
                call.set_outcome("time_limit")
                return
            # Time on hold is added back: a long queue mustn't use up the conversation.
            remaining = self.max_call_seconds + self._hold_credit() - (time.monotonic() - started)
            if remaining <= 0:
                if inbound:
                    await self._say(f"Sorry, I have to go now. I'll pass all this on to {call.owner}. Bye!")
                else:
                    await self._say(f"I'm sorry, I have to go now. Thank you for your help, goodbye.")
                call.set_outcome("time_limit")
                return

            they_spoke = False  # a filler only fits right after they've said something
            queue_line = False  # a line in the queue the model judges; still on hold unless it answers
            if pending_event:
                event, pending_event = pending_event, None
                item, forced = None, True
            else:
                wait = GREETING_PAUSE_SECONDS if self._greeting_pause else LISTEN_SECONDS
                item = await self._next_utterance(timeout=min(wait, remaining))
                forced = False
            if not answered and item not in (None, HANGUP):
                answered = True
                pcm = item[0]
                text = await self._heard(item)
                if not text or is_hold_sound(text):
                    # "Beep." before a voice bot or menu, or a click that isn't
                    # words at all: not someone answering. Wait for real first
                    # words, or introduce into silence.
                    log.info("call %s: %s after answer, not a person; waiting", call.id,
                             f"tone {text!r}" if text else "noise")
                    answered = False
                    first = await self._first_words()
                    if first is HANGUP:
                        call.set_outcome(self._hangup_outcome())
                        return
                    if first is None:
                        answered = True
                        await self._say(call.brief.opening_line)
                        if await self._follow_intro():
                            return
                    else:
                        self.utterances.put_nowait(first)
                    continue
                if text and person_greeting(text, len(pcm) / (self.rate * 2)):
                    # Plain "Hello?" / "Flower Power, Jordan speaking": answer at once.
                    await self._say(opening_lines(call.brief.opening_line)[asks_how_we_are(text)])
                    if await self._follow_intro():
                        return
                    continue
                await self._recording_notice(text)
                self._heard_since_we_spoke.append(text)  # a hold message may loop from here
                voicemail = voicemail_greeting(text)
                if voicemail:
                    # "Please leave a message and we'll get back to you": nothing more
                    # is coming. On 4 December this was taken for the start of a queue
                    # and the call sat silent on someone's voicemail for four minutes.
                    log.info("call %s: voicemail greeting", call.id)
                    self._voicemail = True
                elif recorded_greeting(text):
                    # "Hi, welcome to Optus Sales.": likely a recording with more to come.
                    # Treat what follows like a queue; quiet right after it means a person.
                    log.info("call %s: greeting sounds recorded; listening on", call.id)
                    self._on_hold = True
                    self._greeting_pause = True
                    continue
                item = None  # already transcribed: let the dialog look at it
                event = VOICEMAIL_EVENT if voicemail else (
                    "The call was just answered; their first words are at the end of the conversation.")
                turn_ready = True
            else:
                turn_ready = forced
            if turn_ready:
                pass  # first words already heard; go straight to the dialog
            elif item is HANGUP:
                call.set_outcome(self._hangup_outcome())
                return
            elif item is None:
                if self._superseded_event:
                    # What cut our reply short never became words: reply after all.
                    pending_event, self._superseded_event = self._superseded_event, None
                    continue
                if self._frames:
                    continue  # we're still talking
                if self.segmenter.in_speech:
                    # They're mid-sentence: a long answer only becomes an utterance when
                    # it ends, so this wasn't silence. (A 20 s answer used to get "Are
                    # you still there?" just before it finished.)
                    silent_for = 0
                    continue
                if self._voicemail and not self._introduced():
                    # Quiet after a voicemail greeting, and the model didn't end the
                    # call: their machine is recording us. Go.
                    log.info("call %s: quiet after a voicemail greeting; ending", call.id)
                    call.set_outcome("voicemail")
                    return
                if self._greeting_pause:
                    # They stopped after the greeting: a person, waiting for us.
                    log.info("call %s: quiet after the greeting; introducing", call.id)
                    self._greeting_pause = False
                    self._on_hold = False
                    await self._say(call.brief.opening_line)
                    if await self._follow_intro():
                        return
                    continue
                silent_for += LISTEN_SECONDS
                if silent_for >= self.hold_timeout_seconds:
                    call.set_outcome("no_response")
                    return
                if self._on_hold and not self._introduced():
                    continue  # quiet on hold: wait for a person, don't talk into the queue
                if self._farewell_said:
                    continue  # we said goodbye on an incoming call: no nudges, they hang up
                if silent_for < THINKING_SECONDS and self._we_spoke_last():
                    continue  # they're thinking (or gathering words): don't nudge yet
                if self._we_spoke_last():
                    event = f"No speech from the callee for {silent_for} seconds (on hold, or line quiet)."
                else:
                    event = (
                        f"The callee spoke last and has been quiet for {silent_for} seconds: they've "
                        "finished, it's your turn. Reply to what they said."
                    )
            else:
                silent_for = 0
                self._greeting_pause = False  # the recording carried on
                asked = self._just_asked()
                self._before = []
                heard = [await self._heard(item)]
                # They may have kept talking while we were busy; take it all in.
                while not self.utterances.empty():
                    more = self.utterances.get_nowait()
                    if more is HANGUP:
                        call.set_outcome(self._hangup_outcome())
                        return
                    heard.append(await self._heard(more))
                # A sentence that trails off ("...after we finish the"): let them finish it.
                for _ in range(3):
                    if not sounds_unfinished(next((h for h in reversed(heard) if h), "")):
                        break
                    last = next((h for h in reversed(heard) if h), "")
                    more = await self._next_utterance(timeout=TRAILING_OFF_SECONDS if trails_off(last) else CONTINUE_SECONDS)
                    if more is None:
                        break
                    if more is HANGUP:
                        call.set_outcome(self._hangup_outcome())
                        return
                    heard.append(await self._heard(more))
                # Never start a reply while they're mid-sentence. The wait above can
                # run out just as they start again ("...in the breach of" ... "something,
                # so I need to notify him"), and then we'd talk over the rest.
                # Hold music with no gap in it never stops being "mid-sentence": it
                # mustn't keep us here, or nothing notes that we're in a queue and the
                # wait is charged as conversation.
                # Nor may speech that restarts after every pause: past this the
                # model gets a turn, which is where queues and recordings are told apart.
                mid_until = time.monotonic() + 2 * MID_SENTENCE_MAX_SECONDS
                while (self.segmenter.in_speech and not runs_on(heard, self._unbroken)
                       and time.monotonic() < mid_until):
                    more = await self._next_utterance(timeout=MID_SENTENCE_MAX_SECONDS)
                    if more is None:
                        break
                    if more is HANGUP:
                        call.set_outcome(self._hangup_outcome())
                        return
                    heard.append(await self._heard(more))
                if not any(heard):
                    if self._unbroken >= UNBROKEN_CUTS:
                        # That long without a pause or a word: music.
                        self._on_hold = True
                    if self._superseded_event:
                        # It was only noise that cut our reply short: reply after all.
                        pending_event, self._superseded_event = self._superseded_event, None
                    continue
                said = [h for h in heard if h]
                joined = " ".join(said)
                all_before, first_since_press, after_tones = self._where_heard(said)
                await self._recording_notice(joined)
                self._farewell_said = False  # they're still talking to us
                if all(is_hold_sound(h) for h in said):
                    # Hold tones ("Beep."): nothing to answer.
                    self._on_hold = True
                    continue
                if not self._voicemail and not self._introduced() and voicemail_greeting(joined):
                    log.info("call %s: voicemail greeting", call.id)
                    self._voicemail = True
                    self._heard_since_we_spoke.extend(said)
                    pending_event = VOICEMAIL_EVENT
                    continue
                if self._on_hold and not self._introduced() and (
                    is_promo(joined) or sounds_recorded(joined)
                    or all(hold_noise(h) for h in said)
                ):
                    # In the queue, before anyone has heard our opening: an ad for their
                    # website or Whisper's caption for music (a lone "Thank you." is its
                    # favourite). Stay on hold. Once we've introduced ourselves, the model
                    # decides: it may be the person back. A person coming on says who they
                    # are or asks how they can help, and that doesn't match.
                    log.info("call %s: recording, promotion or music while on hold, ignored", call.id)
                    if not all(hold_noise(h) for h in said):
                        self._queue_lines += 1
                    self._heard_since_we_spoke.extend(said)
                    continue
                if is_repeat(joined, self._heard_since_we_spoke):
                    # The same hold message again while we stayed quiet: a recording.
                    # No reply, and no model turn spent deciding to stay silent.
                    log.info("call %s: hold message repeated, staying on hold", call.id)
                    self._on_hold = True
                    self._queue_lines += 1
                    continue
                self._heard_since_we_spoke.extend(said)
                after_hold = self._on_hold and not self._introduced()
                # In a queue only a universal cue ("Hello?", "are you there?", "Sam
                # speaking") or a short line straight out of hold tones skips the model.
                # Anything else, even a short line after another recorded one ("Staff
                # safety is our priority."), is the model's call: if it stays silent on
                # a person, they say hello again. The same goes for a short line after
                # music in a queue that plays announcements: each one starts after music,
                # and "Scammers are pretending to be from myGov." is seven words.
                quiet_queue = self._queue_lines == 0
                if after_hold:
                    self._queue_lines += 1
                if ((first_since_press
                     or (after_hold and ((after_tones and quiet_queue) or PERSON_CUE.search(joined))))
                        and answered_after_menu(joined)) or (
                        after_hold and person_after_hold(joined)):
                    # "Harvey Norman Moore Park" right after our key press, even garbled
                    # ("Have you no more, Pak?"), or "Hi, we're with Riverside" after
                    # hold tones: a person picked up. Answer at once.
                    log.info("call %s: person answered after the menu or hold; introducing", call.id)
                    self._on_hold = False
                    await self._say(opening_lines(call.brief.opening_line)[asks_how_we_are(joined)])
                    continue
                was_on_hold = self._on_hold
                if HOLD_PHRASE.search(joined):
                    self._on_hold = True  # "Transferring you now": the dialog may thank them, no filler
                elif not RECORDING_HINT.search(joined):
                    if after_hold:
                        # The model decides whether it's a person. Until it answers, we're
                        # still queuing, and that time mustn't count against the call.
                        queue_line = True
                    else:
                        self._on_hold = False
                if all(BARE_HELLO.match(h) for h in said) and time.monotonic() - self._last_said_at < STALE_HELLO_SECONDS:
                    # "Hello?" said over our line: it answers them, unless they didn't
                    # catch it and stay quiet afterwards; then ask again, briefly.
                    log.info("call %s: stale 'hello' already answered by our line", call.id)
                    more = await self._after_stale_hello()
                    if more is None:
                        pending_event = (
                            "They said 'Hello?' while you were talking and have been quiet since: they "
                            "probably didn't hear you. Say it again, short: a brief hi and your question "
                            "in one sentence."
                        )
                    else:
                        self.utterances.put_nowait(more)
                    continue
                if asked and all(is_listening(h) for h in said) and not self._asked_to_go_ahead():
                    # "Okay, go ahead" right after our question: they're listening.
                    log.info("call %s: acknowledgement after our question, waiting for the answer", call.id)
                    continue
                if all(THANKS_ONLY.match(h.strip()) for h in said) and all_before:
                    # Said before our question began: not an answer to it, garbled or not.
                    log.info("call %s: lone thank-you from before our line, ignored", call.id)
                    continue
                if all(THANKS_ONLY.match(h.strip()) for h in said) and time.monotonic() - self._last_said_at > LONE_THANKS_SECONDS:
                    # Whisper's favourite word for line noise, e.g. while they're off
                    # checking a shelf. Not worth a reply.
                    log.info("call %s: lone thank-you long after our question, ignored", call.id)
                    continue
                if asked and all(THANKS_ONLY.match(h.strip()) for h in said):
                    # Whisper hears a short answer ("three") as "Thank you." Don't drop it.
                    event = (
                        "Right after your question they said something short that speech recognition "
                        "heard as a thank-you. It may be a garbled short answer: briefly ask them to "
                        "repeat it (e.g. 'Sorry, was that three?' if you can guess)."
                    )
                elif all_before:
                    event = (
                        "The callee spoke just before your latest line started (their words are just "
                        "above it), so it doesn't answer it. Respond to what they said if needed, and "
                        "wait for the answer to your latest question."
                    )
                elif self._heard_over_us:
                    event = (
                        "The callee spoke while you were still talking (their words are at the end of "
                        "the conversation): it may not answer your latest question. If it doesn't, "
                        "respond to what they said and wait for the answer."
                    )
                else:
                    event = "The callee just spoke (their latest words are at the end of the conversation)."
                    if was_on_hold and not PERSON_CUE.search(joined):
                        event += (
                            " You were on hold, so this may well be another recording: announcements and "
                            "promotions phrased as questions aren't for you. Stay silent unless a person is "
                            "clearly talking to you."
                        )
                    # No "Let me think." into a hold queue, or over someone who
                    # trailed off ("I think it was just the...") and may go on.
                    they_spoke = not self._on_hold and not sounds_unfinished(said[-1])
                    if all(HESITATION.match(h) for h in said):
                        # Just "Ah." and nothing after it: they may still be gathering words.
                        event = (
                            "The callee only hesitated ('ah', 'um') and went quiet. Don't move on: "
                            "briefly invite them to go on, or gently repeat your last question in a few words."
                        )

            # Asked now: the reply is spoken as it streams in, and once our line is
            # in the transcript "a menu is playing" is no longer true of it.
            menu_playing = self._menu_playing()
            turn = await self._turn_with_filler(event, they_spoke)
            if turn is SUPERSEDED:
                self._superseded_event = event  # in case what follows is only noise
                continue
            self._superseded_event = None
            if turn is None:
                return
            if self._voicemail and (turn.say or turn.dtmf) and not turn.end_call:
                self._voicemail = False  # the model took it for something else and is dealing with it
            if not turn.say and not turn.dtmf and not turn.end_call and self._person_waiting():
                # A person picked up (maybe mid hold message) and the dialog chose silence.
                log.info("call %s: person on the line but no reply chosen; introducing", call.id)
                turn.say = call.brief.opening_line
            if queue_line and (turn.say or turn.dtmf):
                self._on_hold = False  # the model took it for a person
            if inbound:
                turn.dtmf = ""  # nobody who rings us is a phone menu
            if turn.dtmf and not menu_playing:
                # Pressing keys at a person (who just said "hello") ends the call.
                log.info("call %s: ignoring dtmf %r, no menu in progress", call.id, turn.dtmf)
                turn.dtmf = ""
                turn.say = turn.say or call.brief.opening_line
            if turn.dtmf:
                call.add_transcript("agent", f"[pressed {turn.dtmf}]")
                self._since_press, self._last_heard = 0, ""
                await self._press(turn.dtmf)
            if turn.say and not turn.spoken:
                await self._say(turn.say)
            if turn.bring_owner and self._can_bring_owner():
                self.owner_attempts += 1
                if not turn.say:
                    await self._say(f"I'll bring {call.owner} in, one moment.")
                pending_event = await handover.Handover(self).run()
                if pending_event is None:
                    return  # the call ended while the owner was being rung or was on it
                continue
            if turn.end_call and inbound:
                # We never hang up on a caller: Purgatory wastes their time, not ours.
                # After our goodbye we just stay quiet until they hang up.
                log.info("call %s: said goodbye; waiting for the caller to hang up", call.id)
                self._farewell_said = True
                continue
            if turn.end_call:
                talked = any(who == "callee" for who, _ in call.transcript)
                if talked and self._introduced() and turn.outcome != "voicemail" and not says_goodbye(turn.say):
                    # Only to someone we've introduced ourselves to: a voice system that
                    # said "Goodbye" has gone.
                    # Some models end the call on "No thanks, I'm just checking." A
                    # person on the other end would notice the missing goodbye.
                    log.info("call %s: ending without a goodbye; adding one", call.id)
                    await self._say("Thanks, bye!")
                if turn.outcome == "voicemail":
                    # A machine: let our message (if any) finish and go. Its beep isn't
                    # someone carrying on after our goodbye.
                    await self._wait_drained(timeout=20)
                elif await self._still_talking_after_goodbye():
                    pending_event = (
                        "They kept talking after your goodbye (their words are at the end of the "
                        "conversation). Respond to what they said properly; wrap up again only once "
                        "they've finished."
                    )
                    continue
                call.set_outcome(turn.outcome if turn.outcome != "in_progress" else "completed")
                return

    async def _still_talking_after_goodbye(self) -> bool:
        """Don't hang up on someone mid-sentence: after our goodbye, listen a
        moment. More than a 'bye'/'thanks' means the conversation isn't over."""
        await self._wait_drained(timeout=20)
        item = await self._next_utterance(timeout=AFTER_GOODBYE_SECONDS)
        if item is None:
            return False
        if item is HANGUP:
            self.utterances.put_nowait(HANGUP)
            return False
        text = await self._heard(item)
        if not text or FAREWELL_ONLY.match(text.strip()) or is_acknowledgement(text):
            return False
        log.info("call %s: still talking after our goodbye", self.call.id)
        log.debug("call %s: after our goodbye they said %r", self.call.id, text)
        return True

    async def _press(self, digits: str) -> None:
        """Press phone-menu keys: real DTMF when we can, in-band tones otherwise
        (many menus ignore tones)."""
        if self.send_dtmf is not None:
            try:
                await self.send_dtmf(digits)
                # Menu choices are harmless, but a brief could also have it key in a reference.
                log.info("call %s: pressed %d key(s) (DTMF via AMI)", self.call.id, len(digits))
                log.debug("call %s: pressed %r", self.call.id, digits)
                return
            except Exception as exc:
                # Keys that already went out must not be pressed again as tones.
                sent = min(getattr(exc, "sent", 0), len(digits))
                log.exception("call %s: AMI DTMF failed after %d of %d key(s), the rest as tones",
                              self.call.id, sent, len(digits))
                digits = digits[sent:]
                if not digits:
                    return
        self._play(dtmf.tones(digits, self.rate), interruptible=False)

    async def _turn_with_filler(self, event: str, they_spoke: bool) -> Turn | None:
        """Get the next turn; if it takes a moment after they've spoken, fill the
        pause with a short pre-rendered 'Let me think.' like a person would."""
        task = self._pending_turn = asyncio.create_task(self._turn(event))
        # Not to recorded greetings, menus or hold messages: only once we're
        # actually talking with someone.
        # Having said something isn't enough: "I don't have one" to a voice system's
        # question isn't a conversation, and it hears "Let me see." as the next answer.
        talking = self._introduced()
        filled = False
        # From here on the finally below owns the task: stopped or failing while
        # the filler is prepared, it would otherwise run on and write to a call
        # that has been wrapped up.
        try:
            if they_spoke and talking and not self._filled_last_turn:
                done, _ = await asyncio.wait({task}, timeout=FILLER_AFTER_SECONDS)
                if not done and not self._frames and not self._streamed_at:
                    options = [f for f in FILLERS if f != self._last_filler]
                    self._last_filler = random.choice(options)
                    pcm = await self._tts(self._last_filler)
                    if not task.done() and not self._streamed_at:  # still nothing to say
                        self._play(pcm, filler=True)
                        log.info("call %s: filler %r while thinking", self.call.id, self._last_filler)
                        filled = True
            self._filled_last_turn = filled
            return await task
        except asyncio.CancelledError:
            if not self._superseded or asyncio.current_task().cancelling():
                # The call is being stopped (not just this reply): the turn must
                # not live on and write to a call that has been wrapped up.
                raise
            log.info("call %s: they carried on before our reply started; answering all of it", self.call.id)
            return SUPERSEDED
        finally:
            if not task.done():
                task.cancel()
                await settle([task], f"call {self.call.id} pending turn")
            self._superseded = False
            self._pending_turn = None

    async def _turn(self, event: str) -> Turn | None:
        call = self.call
        turn = None
        for attempt, limit in enumerate(() if call.dialog_down else TURN_TIMEOUTS):
            self._streamed_at, self._streamed_out = 0.0, False
            try:
                t0 = time.monotonic()
                turn = await self._turn_within(event, limit)
                if self._streamed_at:
                    log.info("call %s: LLM turn %.0f ms, first words after %.0f ms", call.id,
                             (time.monotonic() - t0) * 1000, (self._streamed_at - t0) * 1000)
                else:
                    log.info("call %s: LLM turn %.0f ms", call.id, (time.monotonic() - t0) * 1000)
                break
            except Exception as exc:
                if isinstance(exc, TimeoutError):
                    log.warning("call %s: no dialog turn within %.0f s (attempt %d)", call.id, limit, attempt + 1)
                    call.error = f"dialog LLM gave no reply within {limit:.0f} s"
                else:
                    log.exception("call %s: dialog turn failed (attempt %d)", call.id, attempt + 1)
                    call.error = f"dialog LLM failed: {exc!r}"
                if self._streamed_at:
                    break  # part of a reply is already out: don't start a second one
                if attempt == 0:
                    self._play(await self._tts(BEAR_WITH_ME))
        if turn is None:
            # Pre-rendered: it plays even with the model gone. No more attempts on this call.
            call.dialog_down = True
            call.error = call.error or "dialog LLM unavailable"
            await self._say(unavailable_line(call.owner, call.brief.direction == "inbound"))
            call.set_outcome("technical_failure")
            return None
        if call.error and call.error.startswith("dialog LLM"):
            call.error = None  # the retry worked
        call.set_answers(turn.answers)
        add_note(call.notes, turn.notes)
        call.changed()
        return turn

    def _call_length(self) -> str:
        """How long the call has run, for the model, once that is worth knowing:
        after a long queue it may need to say how long it waited."""
        minutes = int((time.time() - self.call.started) // 60) if self.call.started else 0
        return f" The call has been running for {minutes} minutes." if minutes >= LONG_CALL_MINUTES else ""

    async def _turn_within(self, event: str, limit: float) -> Turn:
        """One model turn, or TimeoutError if no words came within limit seconds.
        A reply that has started streaming gets STREAMING_TURN_SECONDS to finish."""
        call = self.call
        # Only passed when it applies: a dialog that never brings anyone in needn't know the word.
        more = {"bring_owner": True} if self._can_bring_owner() else {}
        if self.joins:
            more["joins"] = self.joins
        task = asyncio.ensure_future(self.dialog.next_turn(
            call.brief, call.transcript, call.answers, event + self._call_length(), call.notes,
            on_sentence=self._say_streamed, **more,
        ))
        try:
            done, _ = await asyncio.wait({task}, timeout=limit)
            if not done and self._streamed_at:
                done, _ = await asyncio.wait({task}, timeout=STREAMING_TURN_SECONDS)
            if not done:
                raise TimeoutError
            return task.result()
        finally:
            if not task.done():
                task.cancel()
                await settle([task], f"call {call.id} model turn")

    async def _follow_intro(self) -> bool:
        """Prepare the first question while the introduction plays, and ask it if
        they stay quiet afterwards, like a person would. If they speak instead,
        drop it and let the main loop answer them. Returns True if the call
        should end."""
        call = self.call
        if call.brief.opening_line.rstrip().endswith("?"):
            return False  # the opening already asked something: wait for the answer
        pending = asyncio.create_task(
            self.dialog.next_turn(call.brief, list(call.transcript), dict(call.answers), INTRO_EVENT, list(call.notes))
        )
        try:
            return await self._ask_after_intro(pending)
        finally:
            # They spoke, hung up, or the call is being stopped: the request must
            # not run on after a call that has been wrapped up.
            if not pending.done():
                pending.cancel()
                await settle([pending], f"call {call.id} first question")

    async def _after_stale_hello(self):
        """What they say once our line has played out, or None if they stay quiet.
        A sentence they have begun as the pause runs out is waited for: on
        7 December a caller was two words into "I'm after Glenn, please" when
        it ran out, was greeted a second time, and then got the reply to
        their sentence straight after it."""
        await self._wait_drained(timeout=30)
        more = await self._next_utterance(timeout=INTRO_PAUSE_SECONDS)
        waited = 0.0
        while more is None and self.segmenter.in_speech and waited < MID_SENTENCE_MAX_SECONDS:
            more = await self._next_utterance(0.25)
            waited += 0.25
        return more

    async def _ask_after_intro(self, pending: asyncio.Task) -> bool:
        call = self.call
        while True:
            await self._wait_drained(timeout=30)
            item = await self._next_utterance(INTRO_PAUSE_SECONDS)
            # They started talking as the pause ran out ("Yes?"): let them finish
            # instead of asking over them.
            waited = 0.0
            while item is None and self.segmenter.in_speech and waited < MID_SENTENCE_MAX_SECONDS:
                item = await self._next_utterance(0.25)
                waited += 0.25
            # A cough over the introduction paused it and it resumed: that's not
            # them speaking. Let the rest play, then wait for them again.
            if item is None or item is HANGUP or len(item) < 4 or await item[3]:
                break
        if item is not None:
            self.utterances.put_nowait(item)  # they spoke (or hung up): the main loop handles it
            return False
        try:
            turn = await asyncio.wait_for(pending, TURN_TIMEOUTS[0])
        except Exception as exc:
            # Failed or stuck: ask again the usual way, which retries once and
            # otherwise apologises, rather than leave them in silence.
            log.warning("call %s: preparing the first question failed: %r", call.id, exc)
            turn = await self._turn(INTRO_EVENT)
            if turn is None:
                return True
        else:
            call.set_answers(turn.answers)
            add_note(call.notes, turn.notes)
            call.changed()
        if turn.say and not turn.spoken:
            await self._say(turn.say)
        if turn.end_call:
            call.set_outcome(turn.outcome if turn.outcome != "in_progress" else "completed")
            return True
        return False

    async def _first_words(self):
        """The first utterance after answer, or None after SILENT_ANSWER_SECONDS
        of quiet. Never gives up while they're mid-sentence."""
        waited = 0.0
        while True:
            item = await self._next_utterance(timeout=0.5)
            if item is not None:
                return item
            waited += 0.5
            if waited >= SILENT_ANSWER_SECONDS and not self.segmenter.in_speech:
                return None
            if waited >= 60:
                return None

    def _person_waiting(self) -> bool:
        """Their latest words have a person-answering cue and we haven't spoken to
        them since (only key presses, or nothing)."""
        for who, text in reversed(self.call.transcript):
            if who == "agent" and not text.startswith("[pressed"):
                return False
            if who == "callee" and PERSON_CUE.search(text):
                return True
        return False

    async def _recording_notice(self, text: str) -> None:
        """Their recorded announcement says the call is recorded: say ours is
        too, once, before we've introduced ourselves. Only to a machine: a person
        who mentions recording gets an honest answer from the model if they ask."""
        brief = self.call.brief
        if (brief.recording_notice and brief.direction != "inbound" and not self._notice_given
                and not self._introduced() and HEARD_RECORDING_NOTICE.search(text) and not PERSON_CUE.search(text)):
            self._notice_given = True
            log.info("call %s: their announcement says the call is recorded; saying ours is too", self.call.id)
            await self._say(RECORDING_NOTICE)

    def _introduced(self) -> bool:
        """We've said our opening line. A hold after that is them checking
        something, and whoever comes back gets a real reply, not the intro again."""
        opening = self.call.brief.opening_line
        # The model's own version counts too: it puts their name in ("Hi Sandra,
        # I'm Alex's assistant..."), and then the line no longer ends with ours.
        who_we_are = f"{self.call.owner}'s assistant".lower()
        # An interruption tags the line; we still said who we are.
        return any(who == "agent" and (text.removesuffix(" [interrupted]").endswith(opening)
                                       or who_we_are in text.lower())
                   for who, text in self.call.transcript)

    def _where_heard(self, said: list[str]) -> tuple[bool, bool, bool]:
        """Where the lines just heard stand in the conversation. A line said
        before our latest one began is filed above it, so they aren't simply
        the last lines of the transcript. Returns:
        - all of it was said before our latest line began (it answers nothing);
        - it's the first thing since our key press. Only that can be a person
          picking up: a recording that has been talking since the press isn't
          one, however short its next line ("It'll arrive in about three to
          four weeks."), and neither is the menu's last sentence, still being
          transcribed when we pressed;
        - it came straight after hold tones or music ("Beep. Beep." then "Hi,
          we're with Riverside")."""
        after = self._before.count(False)
        all_before = after == 0
        first_since_press = self._since_press == 0 and after > 0
        after_tones = bool(self._last_heard) and hold_noise(self._last_heard)
        if self._since_press is not None:
            self._since_press += after
        self._last_heard = said[-1]
        return all_before, first_since_press, after_tones

    def _we_spoke_last(self) -> bool:
        return bool(self.call.transcript) and self.call.transcript[-1][0] == "agent"

    def _just_asked(self) -> bool:
        """Our last line was a question still waiting for an answer."""
        return bool(self.call.transcript) and self.call.transcript[-1][0] == "agent" and self.call.transcript[-1][1].rstrip().endswith("?")

    def _asked_to_go_ahead(self) -> bool:
        """Our last line only asked whether we may ask ("Could I ask a few quick
        questions?"): "Yeah." is the answer to that, not them waiting for more."""
        ours = next((text for who, text in reversed(self.call.transcript) if who == "agent"), "")
        return bool(MAY_I_ASK.search(ours))

    def _menu_playing(self) -> bool:
        """A phone menu is among what they've said since we last spoke or pressed
        a key. Not just their latest words: the options are often followed by an
        advert ("Want to save time? Book online") or come one utterance each, and
        the menu is still waiting for a key. A person who has answered since ends it."""
        for who, text in reversed(self.call.transcript):
            if who == "agent":
                return False
            if MENU_KEYS.search(text):
                return True
            if PERSON_CUE.search(text):
                return False
        return False

    def _hangup_outcome(self) -> str:
        """They hung up; if we already had every answer, the call still did its job."""
        brief = self.call.brief
        return "completed" if all(q in self.call.answers for q in brief.questions) else "hung_up"

    async def _heard(self, item: tuple) -> str:
        pcm, overlapped_line, *rest = item
        # Utterances in a row that the VAD ended at its longest (20 s), not at a pause.
        self._unbroken = self._unbroken + 1 if len(pcm) >= self.segmenter.max_bytes else 0
        # When they started speaking, from the VAD; else roughly, from its length.
        began = rest[0] if rest else time.time() - len(pcm) / (2 * self.rate)
        # A sound that paused our line is already being transcribed (see _feed_vad).
        judging = rest[1] if len(rest) > 1 else None
        text = await (judging or self._listen(pcm, overlapped_line))
        last = self.call.transcript[-1] if self.call.transcript else ("", "")
        if text and self._on_hold and hold_noise(text) and last[0] == "callee" and hold_noise(last[1]):
            # Whisper captions hold music as "Thank you." every few seconds: an hour
            # in a queue is hundreds of them. The record keeps the first of a run.
            self._before.append(False)
        elif text:
            # Said before our latest line began: it can't answer that line.
            self._before.append(self.call.add_transcript("callee", text, at=began))
            # Lets the dialog know it may not answer the question we were asking.
            self._heard_over_us = bool(overlapped_line)
        return text

    async def _listen(self, pcm: bytes, overlapped_line: str | None, paused: float | None = None) -> str:
        """What they said: "" for noise, our own echo, or a reaction while we
        spoke. paused: the pause this sound caused (its _paused_at), which the
        verdict settles: dropped for words, resumed for anything else. Only
        that pause: by the time Whisper answers, the line may have resumed and
        another sound paused a later one."""
        text = ""
        if len(pcm) >= self.frame_bytes * MIN_UTTERANCE_MS // ass.FRAME_MS:
            t0 = time.monotonic()
            text = await self._stt(pcm)
            # Timing at INFO; what was said only at DEBUG (LOG_LEVEL=DEBUG), so routine
            # logs don't collect names, numbers or booking references. The call
            # database has the transcript anyway.
            log.info("call %s: STT %.0f ms (%d chars)", self.call.id, (time.monotonic() - t0) * 1000, len(text))
            log.debug("call %s: heard %r", self.call.id, text)
        if text and overlapped_line and (is_echo(text, overlapped_line)
                                         or is_echo(text, self._as_spoken(overlapped_line))):
            log.info("call %s: echo of our own line, ignored", self.call.id)
            log.debug("call %s: echo was %r", self.call.id, text)
            text = ""
        elif text and overlapped_line and is_acknowledgement(text):
            # "Thank you" / "okay" said over us is a reaction, not an answer.
            log.info("call %s: reaction while we spoke, not an answer", self.call.id)
            log.debug("call %s: reaction was %r", self.call.id, text)
            text = ""
        if paused is not None and self._paused_at == paused:
            if text:
                self._interrupt()
            else:
                log.info("call %s: noise, resuming speech", self.call.id)
                self._paused_at = None
        return text

    @property
    def _on_hold(self) -> bool:
        return self._on_hold_flag

    @_on_hold.setter
    def _on_hold(self, value: bool) -> None:
        # Track time on hold: it's added back to the call's time limit.
        if value and not self._on_hold_flag:
            self._hold_started = time.monotonic()
        elif not value and self._on_hold_flag and self._hold_started is not None:
            self._held_seconds += time.monotonic() - self._hold_started
            self._hold_started = None
        self._on_hold_flag = value

    def _hold_total(self) -> float:
        current = time.monotonic() - self._hold_started if self._on_hold_flag and self._hold_started else 0.0
        with_owner = time.monotonic() - self.handover_started if self.mode != "call" else 0.0
        return self._held_seconds + current + self.handover_seconds + with_owner

    def _can_bring_owner(self) -> bool:
        return (self.bring_owner is not None and self.mode == "call"
                and self.owner_attempts < handover.MAX_ATTEMPTS and self.call.brief.direction != "inbound")

    def _hold_credit(self) -> float:
        """Hold time that isn't counted against the call's length. At most
        max_hold_seconds over the whole call: "one moment" every few minutes
        would otherwise keep a call open for as long as the other side liked.
        None on an incoming call, where the caller is the one saying it."""
        if self.call.brief.direction == "inbound":
            return 0.0
        return min(self._hold_total(), float(self.max_hold_seconds))

    async def _say(self, text: str) -> None:
        """Start speaking as soon as the first sentence is rendered; the rest is
        rendered while that plays."""
        self._heard_since_we_spoke = []
        self.call.add_transcript("agent", text)
        self._since_press, self._last_heard = None, ""
        self._speaking_line = text
        self._last_said_at = time.monotonic()
        self._cut = False
        for i, sentence in enumerate(split_sentences(text)):
            t0 = time.monotonic()
            pcm = await self._tts(sentence)
            if self._cut:
                break  # they interrupted while this was rendering
            log.info("call %s: TTS %.0f ms (%d chars)", self.call.id, (time.monotonic() - t0) * 1000, len(sentence))
            log.debug("call %s: saying %r", self.call.id, sentence)
            if i == 0:
                self._play(pcm)
            else:
                self._frames.extend(ass.split_frames(pcm, self.rate))
                self._drained.clear()

    async def _say_streamed(self, sentence: str) -> None:
        """One sentence of the reply, as soon as it has streamed in. The first
        starts a new line in the transcript; later ones extend it."""
        first = not self._streamed_at
        if first:
            self._streamed_at = time.monotonic()  # no filler from now on
        t0 = time.monotonic()
        pcm = await self._tts(sentence)
        log.info("call %s: TTS %.0f ms (%d chars)", self.call.id, (time.monotonic() - t0) * 1000, len(sentence))
        log.debug("call %s: saying %r", self.call.id, sentence)
        if not first and self._cut:
            return  # they interrupted this reply: the rest stays unsaid and unwritten
        if first:
            self._cut = False
            self._heard_since_we_spoke = []
            self.call.add_transcript("agent", sentence)
            self._since_press, self._last_heard = None, ""
            self._speaking_line = sentence
            self._last_said_at = time.monotonic()
            self._streamed_out = True
            self._play(pcm)
            return
        who, text = self.call.transcript[-1]
        self.call.transcript[-1] = (who, f"{text} {sentence}")
        self.call.changed()
        self._speaking_line = self.call.transcript[-1][1]
        self._frames.extend(ass.split_frames(pcm, self.rate))
        self._drained.clear()

    def _play(self, pcm: bytes, interruptible: bool = True, filler: bool = False) -> None:
        # Keypad tones must play out even while a phone menu keeps talking.
        self._interruptible = interruptible
        self._filler = filler
        self._paused_at = None
        self._frames.extend(ass.split_frames(pcm, self.rate))
        self._drained.clear()
        if self.barge_in:
            # Only interruptions need the stricter start; otherwise it just clips
            # the first syllables of someone answering as we finish.
            self.segmenter.start_frames = START_MS_SPEAKING // 20

    async def _next_utterance(self, timeout: float):
        try:
            return await asyncio.wait_for(self.utterances.get(), timeout)
        except TimeoutError:
            return None

    def _as_spoken(self, line: str) -> str:
        """The line as the voice said it (our number in words, respellings):
        that is what comes back as echo, not what was written."""
        spoken = getattr(self.speech, "spoken", None)
        return spoken(line) if spoken else line

    async def _wait_drained(self, timeout: float) -> None:
        try:
            await asyncio.wait_for(self._drained.wait(), timeout)
        except TimeoutError:
            pass

    # Audio in / out

    async def _read_loop(self) -> None:
        try:
            while True:
                kind, payload = await ass.read_message(self.reader)
                if kind in ass.AUDIO_RATES:
                    self._audio_clock = time.monotonic()
                    pcm = self._to_session_rate(kind, payload)
                    if self.mode == "conference" and self.owner_leg is not None:
                        self.owner_leg.from_callee.push(pcm)  # the owner hears them
                    self._feed_vad(pcm)
                elif kind in (ass.KIND_HANGUP, ass.KIND_ERROR):
                    break
                else:
                    log.debug("call %s: ignoring AudioSocket kind %#x", self.call.id, kind)
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        except Exception as exc:
            # Not a hang-up: say so, or the call is filed as one and nothing is logged.
            log.exception("call %s: reading the PBX's audio failed", self.call.id)
            self.call.error = self.call.error or f"Reading the audio failed: {exc!r}"
        finally:
            self.hung_up = True
            # Nobody is listening: what was still to be said is dropped, so that
            # nothing waits up to 30 s for it to finish playing.
            self._frames.clear()
            self._drained.set()
            self.utterances.put_nowait(HANGUP)
            self.side.put_nowait(("callee", handover.HANGUP, time.time()))

    def _feed_vad(self, pcm: bytes) -> None:
        if self.mode != "call":
            # On hold, or in the conference with the owner: what the callee says
            # is written down by the handover and answers nothing. In the
            # conference their speech stops ours, as the owner's does.
            if self.owner_leg is not None and not self.owner_leg.listening:
                return  # told to leave the two of them to it: the audio crosses, nothing is kept
            for event, utterance in self.segmenter.push(pcm):
                if event == "start":
                    self._speech_began = time.time() - self.segmenter.start_frames * ass.FRAME_MS / 1000
                    if self.mode == "conference":
                        self._frames.clear()
                        if self.owner_leg is not None:
                            self.owner_leg.stop_speaking()
                else:
                    self.side.put_nowait(("callee", utterance, self._speech_began))
            return
        for event, utterance in self.segmenter.push(pcm):
            if event == "start":
                # Remember what we were saying when it started, for the echo check.
                # Answering as our question ends isn't talking over us: only count it
                # as overlap when a good part of our line was still to come.
                still_to_say = len(self._frames) * ass.FRAME_MS / 1000
                self._overlapped_line = self._speaking_line if still_to_say > OVERLAP_MIN_SECONDS else None
                # Speech is confirmed after start_frames of voice: it began that long ago.
                self._speech_began = time.time() - self.segmenter.start_frames * ass.FRAME_MS / 1000
                self._on_speech_start()
            elif self._paused_at is not None:
                # It paused our line. Whoever reads utterances may be busy (waiting for
                # the introduction to play out, or for the rest of a streamed reply), so
                # judge it now: noise must not leave the line paused until it's dropped.
                judging = asyncio.ensure_future(self._listen(utterance, self._overlapped_line, self._paused_at))
                self._judging.add(judging)
                judging.add_done_callback(self._judged)
                self.utterances.put_nowait((utterance, self._overlapped_line, self._speech_began, judging))
            else:
                self.utterances.put_nowait((utterance, self._overlapped_line, self._speech_began))

    def _judged(self, judging: asyncio.Task) -> None:
        self._judging.discard(judging)
        if not judging.cancelled():
            judging.exception()  # whoever reads the utterance gets it; don't warn if nobody does

    async def _gap_filler(self) -> None:
        """Asterisk sends no frames at all while the far side is silent on some
        paths (e.g. Local channels); count missing audio as silence so the
        callee's turn still ends."""
        while True:
            await asyncio.sleep(0.1)
            missing = time.monotonic() - self._audio_clock
            if missing >= 0.1:
                frames = int(missing / 0.02)
                self._feed_vad(self.silence * frames)
                self._audio_clock += frames * 0.02

    def _to_session_rate(self, kind: int, payload: bytes) -> bytes:
        rate = ass.AUDIO_RATES[kind]
        # Samples are two bytes. A payload cut between them would shift every
        # sample after it by a byte, which the detector hears as constant noise.
        payload = self._odd_byte + payload
        self._odd_byte = payload[len(payload) - len(payload) % 2:]
        payload = payload[:len(payload) - len(payload) % 2]
        if rate != self._in_rate:
            log.info("call %s: receiving %d Hz audio (kind %#x)", self.call.id, rate, kind)
            self._in_rate = rate
            self._resampler = soxr.ResampleStream(rate, self.rate, 1, dtype="int16") if rate != self.rate else None
        if self._resampler is None:
            return payload
        return self._resampler.resample_chunk(np.frombuffer(payload, dtype=np.int16)).tobytes()

    def _on_speech_start(self) -> None:
        if self.barge_in and self._interruptible and self._frames and self._paused_at is None:
            self._paused_at = time.monotonic()
        pending = self._pending_turn
        only_filler = bool(self._frames) and self._filler
        if (pending is not None and not pending.done() and not self._streamed_out and (not self._frames or only_filler)
                and not self._menu_playing()):
            # Still working out our reply and nothing of it played yet (at most a
            # "let me think"): they're carrying on. Drop the filler and the reply,
            # or it would start up over them. That holds while the first sentence
            # is being rendered too: words that have arrived aren't words said.
            # Not during a phone menu: a recording carries on whatever we do, and
            # its options come seconds apart, so the key would never go out.
            if only_filler:
                self._frames.clear()
                self._paused_at = None
            self._superseded = True
            pending.cancel()

    def _interrupt(self) -> None:
        """The callee really is talking over us: drop the rest of our sentence."""
        self._paused_at = None
        if self._frames:
            self._frames.clear()
            self.call.mark_interrupted()
            self._cut = True  # sentences of this line still being rendered stay unsaid

    async def _send_loop(self) -> None:
        """Stream 20 ms frames continuously: our speech, or silence between
        turns. Asterisk drops an AudioSocket that goes quiet for 2 seconds."""
        next_at = time.monotonic()
        while True:
            paused_for = time.monotonic() - self._paused_at if self._paused_at is not None else 0.0
            if paused_for > BARGE_IN_CONFIRM_SECONDS and self.segmenter.in_speech:
                self._interrupt()  # they've kept talking: it's not noise
            elif paused_for > BARGE_IN_GIVE_UP_SECONDS:
                # The sound ended and nothing has said what it was.
                log.info("call %s: no verdict on what paused us, resuming speech", self.call.id)
                self._paused_at = None
            if self._paused_at is not None:
                frame = self.silence
            elif self._frames:
                frame = self._frames.popleft()
            else:
                if not self._drained.is_set():
                    self.segmenter.start_frames = START_MS_IDLE // 20
                    self._drained.set()
                frame = self.silence
            if self.mode == "hold" and frame is self.silence:
                if not self._hold_tone:
                    self._hold_tone = handover.hold_tone(self.rate)
                frame = self._hold_tone[self._hold_tone_at % len(self._hold_tone)]
                self._hold_tone_at += 1
            elif self.mode == "conference" and self.owner_leg is not None:
                frame = handover.mix(frame, self.owner_leg.to_callee.pop())  # they hear the owner
            self.writer.write(ass.encode(self.out_kind, frame))
            await self.writer.drain()
            next_at += 0.02
            delay = next_at - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            else:
                next_at = time.monotonic()
