# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Darek Margas. See NOTICE.
"""Campaigns: a piece of work with a purpose and an end date, and the
callbacks that come in while it is open.

A campaign is what the screener is told when one is open and approved: its
purpose, the questions to ask a caller who fits it, and a short list of what
may be said to someone who rings in. Nothing else. The in-call model never
sees a list of calls, or any call's brief, answers or transcript, so a caller
who talks it round has only that much to hear.

Which outgoing call a callback belongs to is worked out here, in code, after
the incoming call has ended: first by the caller's number, then by a fuzzy
match on the organisation the caller named. The result is one call or none.
There is no prompt in this file and no model reads the caller's words to
decide anything.
"""

import re
import time
from datetime import datetime, timedelta
import uuid
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Any
from zoneinfo import ZoneInfo

import phonenumbers
from phonenumbers import PhoneNumberFormat

from .dialing import DialRules, dial_digits, number_identity, number_is_type  # noqa: F401 (dial_digits: tests)
from .dialog import Brief, is_real_answer

# Organisations that don't return calls and rarely ring at all. A caller who
# names one is unverified whatever else is true, their numbers never count for
# a match, and no return call is proposed to them. CALLBACK_NEVER replaces it;
# CALLBACK_NEVER=none switches it off.
NEVER_RING_BACK = (
    "bank", "credit union", "insurance", "insurer", "super", "medicare", "centrelink", "mygov", "services australia",
    "tax office", "taxation", "ato", "police", "court", "sheriff", "immigration", "home affairs", "customs", "nbn",
    "telstra", "optus", "vodafone", "paypal", "microsoft", "apple", "amazon", "visa", "mastercard", "amex",
    "american express",
)

# Words that say what kind of place it is or who answered, not which one.
FILLER = {
    "the", "a", "an", "of", "and", "at", "in", "on", "for", "from", "reception", "front", "desk", "office", "staff",
    "team", "pty", "ltd", "inc", "co", "company",
}

# What the screener recorded that goes on to the original call and into a
# return call's brief. Fixed names, so a caller can't add a field.
CARRIED = ("caller_name", "organisation", "reason", "message", "callback")
CAMPAIGN_PREFIX = "campaign_"  # the campaign's own questions, as the screener records them


@dataclass
class Campaign:
    id: str
    name: str
    purpose: str  # written to be safe to say out loud
    created: float
    closes: float
    questions: dict[str, str] = field(default_factory=dict)  # for a caller who fits the purpose
    may_share: list[str] = field(default_factory=list)  # on calls the agent places
    incoming_share: list[str] = field(default_factory=list)  # with someone who rings in: narrower
    approved: float | None = None  # by the owner; until then incoming calls are not told about it
    closed: float | None = None

    def is_open(self, now: float | None = None) -> bool:
        return self.closed is None and (now or time.time()) < self.closes

    def is_live(self, now: float | None = None) -> bool:
        """Open and approved: the screener is told about it."""
        return self.approved is not None and self.is_open(now)

    def state(self, now: float | None = None) -> str:
        if self.closed is not None:
            return "closed"
        if (now or time.time()) >= self.closes:
            return "ended"
        return "open" if self.approved is not None else "awaiting_approval"

    def to_row(self) -> dict[str, Any]:
        return dict(self.__dict__)


def new_campaign(name: str, purpose: str, days: float, questions: dict[str, str], may_share: list[str],
                 incoming_share: list[str], approved: bool) -> Campaign:
    now = time.time()
    return Campaign(id=str(uuid.uuid4()), name=name.strip(), purpose=purpose.strip(), created=now,
                    closes=now + days * 86400, questions=dict(questions), may_share=list(may_share),
                    incoming_share=list(incoming_share), approved=now if approved else None)


# ---- what the screener is told ----

SCREENER_PARAGRAPH = """

People returning a call. {owner}'s assistant has lately rung some businesses about this: {purpose}
A caller who says they are returning a call, had a missed call from this number, or got a message from an
assistant, and whose business fits that, is probably one of them. For such a caller:
- Ask which business they are from, if they haven't said.
- Ask the questions under "Things to find out" whose names start with "{prefix}", one per turn, and record the
  answers there. If they answer them, the call has done its job.
- Answer their questions only from "You may share". If they ask for anything else (other dates, names, an
  address, how long, how many, what was said before), say you don't have that in front of you.
- If they can't talk now, or would rather be rung back, the return call is yours to make, not {owner}'s. Ask
  it that way, before they have to offer: "When would be a good time for me to ring you back, and on which
  number?" Record both under "callback". Don't promise the time: say you'll try for it.
- You don't know which businesses were rung or what was said to them, and you have no list. Never say that a
  call was or wasn't made to them. Before you finish, say that you'll look for the call and ring them back if
  there is something to follow up. That is all you can promise.
A caller whose business doesn't fit, or who is chasing something else, gets the usual treatment above. So does
anyone who says they're from one of the organisations that almost never ring: the purpose is not for them."""

RECORDED_LATER = " After their first answer, tell them once, in a few words, that the call is recorded."


def screener_additions(campaign: Campaign, owner: str) -> tuple[str, dict[str, str], list[str]]:
    """What an open campaign adds to the screener's brief: a paragraph for its
    context, questions and share items. Everything here may be heard by anyone
    who rings, so it comes from the campaign's incoming side only."""
    paragraph = SCREENER_PARAGRAPH.format(owner=owner, purpose=campaign.purpose, prefix=CAMPAIGN_PREFIX)
    questions = {"returning_call": "yes, if they say they are returning a call or a message from an assistant"}
    questions.update({CAMPAIGN_PREFIX + name: text for name, text in campaign.questions.items()})
    share = [f"what the earlier calls were about: {campaign.purpose}"] + list(campaign.incoming_share)
    return paragraph, questions, share


def short_greeting(owner: str) -> str:
    """While a campaign is open the greeting asks first. Nine seconds of
    preamble lost a visitor centre that rang back on 30 November."""
    return f"Hi, {owner}'s assistant speaking. How can I help?"


# ---- which call a callback belongs to ----

@dataclass
class Settings:
    threshold: float = 0.72  # how alike the names must be
    margin: float = 0.12  # and how far ahead of the next-best callee
    aliases: dict[str, str] = field(default_factory=dict)  # as Whisper hears it -> as it is written
    never: tuple[str, ...] = NEVER_RING_BACK
    never_types: tuple[str, ...] = ("shared_cost", "toll_free", "premium")
    returns_per_call: int = 1
    returns_per_day: int = 5
    returns_per_caller: int = 1


@dataclass
class Match:
    call: dict[str, Any]
    how: str  # "number", "forwarded" (a number our call to them was passed on to) or "name"
    score: float = 1.0


def name_tokens(text: str, aliases: dict[str, str] | None = None) -> list[str]:
    text = (text or "").lower()
    for heard, written in (aliases or {}).items():
        text = text.replace(heard.lower(), written.lower())
    return [w for w in re.findall(r"[a-z0-9]+", text) if w not in FILLER]


def name_score(heard: str, callee: str, aliases: dict[str, str] | None = None) -> float:
    """0 to 1. The callee as written often has more in it than the caller says
    ("Nicholas Royal Motel reception, Hay"), so the heard name is also laid
    against each stretch of the callee of about its own length. Only when the
    caller gave two words or more: one word ("a motel") is a kind of place as
    often as a name, so it is compared with the callee's whole name and
    nothing shorter. By likeness, not letter for letter: Whisper's spelling of
    a one-word name still has to pass."""
    a, b = name_tokens(heard, aliases), name_tokens(callee, aliases)
    if not a or not b or len("".join(a)) < 4:
        return 0.0
    said = " ".join(a)
    best = SequenceMatcher(None, said, " ".join(b)).ratio()
    for size in {len(a), len(a) + 1} if len(a) > 1 else ():
        for start in range(0, max(len(b) - size, 0) + 1):
            best = max(best, SequenceMatcher(None, said, " ".join(b[start:start + size])).ratio())
    return best


def never_rings_back(name: str, never: tuple[str, ...]) -> bool:
    words = " " + " ".join(re.findall(r"[a-z0-9]+", (name or "").lower())) + " "
    return any(" " + " ".join(re.findall(r"[a-z0-9]+", entry.lower())) + " " in words for entry in never if entry.strip())


def _identity(phone: str, rules: DialRules) -> str | None:
    try:
        return number_identity(phone, rules)
    except ValueError:
        return None


def forwarded_numbers(call: dict[str, Any]) -> list[str]:
    """The numbers a call was passed on to, as far as the signalling said: the
    targets the PBX followed, the one the network named, the line that answered."""
    found = (call.get("schedule") or {}).get("forwarded") or {}
    network = found.get("network") or {}
    return [n for n in [*(found.get("pbx") or []), network.get("to"), found.get("answered_as")] if n]


DIALLED_STATUSES = {"dialing", "ringing", "connected", "finished", "not_answered"}


def dialled_at(call: dict[str, Any]) -> float | None:
    """When this call last went out to the PBX, or None if it never did. Nobody
    rings back a call that is still waiting for its time or for approval. A
    call that failed or was cancelled counts only if it got as far as dialling."""
    schedule = call.get("schedule") or {}
    attempts = schedule.get("attempts") or []
    at = schedule.get("dialled") or (attempts[-1].get("at") if attempts else None) or call.get("started")
    if at:
        return float(at)
    # Calls recorded before the dial time was kept: go by how they ended.
    return float(call["created"]) if call.get("status") in DIALLED_STATUSES else None


def first_dialled_at(call: dict[str, Any]) -> float | None:
    """When this call first went out: a call that was retried may have been
    rung back after its first attempt."""
    schedule = call.get("schedule") or {}
    attempts = schedule.get("attempts") or []
    first = attempts[0].get("at") if attempts else None
    last = dialled_at(call)
    return min(float(first), last) if first and last else last


def dialled_before(call: dict[str, Any], arrived: float | None) -> float | None:
    """The last time this call went out before an incoming call arrived: what
    the caller can be returning. An attempt made after they rang isn't it."""
    last = dialled_at(call)
    if arrived is None or last is None or last <= arrived:
        return last
    schedule = call.get("schedule") or {}
    times = [float(a["at"]) for a in schedule.get("attempts") or [] if a.get("at")]
    earlier = [at for at in times if at <= arrived]
    return max(earlier) if earlier else first_dialled_at(call)


def was_rung(calls: list[dict[str, Any]], caller: str, rules: DialRules) -> bool:
    """Whether one of these calls went out to the number now ringing in, or
    was passed on to it. The PBX asks before it decides where an incoming call
    goes, so nothing the caller says counts yet: only the number."""
    rang_from = _identity(caller, rules)
    if not rang_from:
        return False
    for call in calls:
        if (call.get("brief") or {}).get("direction") == "inbound" or first_dialled_at(call) is None:
            continue
        if rang_from in (_identity(number, rules) for number in [call["phone"], *forwarded_numbers(call)]):
            return True
    return False


def _by_name(candidates: list[dict[str, Any]], organisation: str, rules: DialRules,
             settings: Settings) -> tuple[float, dict[str, Any]] | None:
    """The one place among these that the name given fits, with its score."""
    # One score per place rung, however many times it was rung.
    best: dict[str, tuple[float, dict[str, Any]]] = {}
    for call in candidates:
        score = name_score(organisation, call.get("callee") or "", settings.aliases)
        key = _identity(call["phone"], rules) or call["phone"]
        if key not in best or score > best[key][0]:
            best[key] = (score, call)
    ranked = sorted(best.values(), key=lambda item: item[0], reverse=True)
    if not ranked or ranked[0][0] < settings.threshold:
        return None
    if len(ranked) > 1 and ranked[0][0] - ranked[1][0] < settings.margin:
        return None  # two places it could be: none is better than a guess
    return ranked[0]


def match_callback(calls: list[dict[str, Any]], caller: str, organisation: str, rules: DialRules,
                   settings: Settings, arrived: float | None = None) -> Match | None:
    """The outgoing call of this campaign that an incoming call belongs to, or
    None. calls: the campaign's calls, any order. Only calls that were dialled:
    where a place was rung more than once, the one dialled last before the
    incoming call. arrived: when the incoming call came in. A call first
    dialled after that can't be what it returns, though by the time this runs
    it may have gone out."""
    if never_rings_back(organisation, settings.never):
        return None
    candidates = []
    for call in calls:
        if (call.get("brief") or {}).get("direction") == "inbound" or (call.get("links") or {}).get("return_of"):
            continue
        if never_rings_back(call.get("callee") or "", settings.never):
            continue
        first = first_dialled_at(call)
        if first is None or (arrived is not None and first > arrived):
            continue
        try:
            if number_is_type(call["phone"], rules, settings.never_types):
                continue
        except ValueError:
            continue
        candidates.append(call)
    # Newest first, by the attempt the caller can have heard: a retry that
    # went out after they rang doesn't put its call in front.
    candidates.sort(key=lambda call: dialled_before(call, arrived), reverse=True)

    rang_from = _identity(caller, rules)
    if rang_from:
        for call in candidates:
            if _identity(call["phone"], rules) == rang_from:
                return Match(call, "number")
        # A place that forwards its line rings back from where the call ended up.
        forwarded = [call for call in candidates
                     if rang_from in (_identity(number, rules) for number in forwarded_numbers(call))]
        places = {_identity(call["phone"], rules) or call["phone"] for call in forwarded}
        if len(places) == 1:
            return Match(forwarded[0], "forwarded")
        if forwarded:
            # Several places rung end up at this number (one answering service
            # for three hire firms). The number can't say which: the name has
            # to, among those places only, or there is no match.
            named = _by_name(forwarded, organisation, rules, settings)
            return Match(named[1], "forwarded", round(named[0], 2)) if named else None

    named = _by_name(candidates, organisation, rules, settings)
    return Match(named[1], "name", round(named[0], 2)) if named else None


# ---- the return call ----

def what_they_said(answers: dict[str, str], questions=()) -> dict[str, str]:
    """The parts of the screener's record that travel: fixed fields and the
    campaign's own questions, placeholders dropped. questions: the campaign's
    question names; a "campaign_..." field it never asked is not carried, since
    the name of a field is the model's to write and a caller can talk to it."""
    carried = set(CARRIED) | {CAMPAIGN_PREFIX + name for name in questions or ()}
    said = {}
    for name, value in (answers or {}).items():
        if name in carried and isinstance(value, str) and is_real_answer(value):
            said[name] = value.strip()[:500]
    return said


def by_number(how: str | None, score: float | None = None) -> bool:
    """Was a callback tied to its call by a number alone: the one dialled, or
    the one place it was forwarded to? A match that needed the name the caller
    gave is a caller's word for who they are."""
    return how == "number" or (how == "forwarded" and score is None)


def answered_on_callbacks(call: dict[str, Any], said: dict[str, str] | None = None,
                          how: str | None = None, score: float | None = None) -> tuple[set[str], set[str]]:
    """Names of the campaign's questions that someone ringing back about this
    call answered: (from the number, by name only). The second set is what a
    caller who only named the business said, less what the first has. said,
    how, score: a callback not attached to the call yet."""
    backs = [(back.get("said") or {}, by_number(back.get("how"), back.get("score")))
             for back in (call.get("links") or {}).get("callbacks") or []]
    if said:
        backs.append((said, by_number(how, score)))
    sets: dict[bool, set[str]] = {True: set(), False: set()}
    for words, numbered in backs:
        sets[numbered] |= {name.removeprefix(CAMPAIGN_PREFIX) for name in words if name.startswith(CAMPAIGN_PREFIX)}
    return sets[True], sets[False] - sets[True]


def unanswered(call: dict[str, Any]) -> dict[str, str]:
    """The call's questions it didn't get an answer to itself."""
    answers = call.get("answers") or {}
    return {name: text for name, text in ((call.get("brief") or {}).get("questions") or {}).items()
            if not is_real_answer(str(answers.get(name) or ""))}


def open_questions(call: dict[str, Any], said: dict[str, str] | None = None,
                   how: str | None = None, score: float | None = None) -> dict[str, str]:
    """The call's questions nobody has answered: not on the call, and not on a
    callback from the number that was rung, under the same name. Names are all
    there is to go by: no model reads what a caller said to decide whether it
    answers something else, so a campaign question closes a call's question
    only when both have one name. A callback matched by the name the caller
    gave closes nothing: anyone can ring in and name a business."""
    later, _ = answered_on_callbacks(call, said, how, score)
    return {name: text for name, text in unanswered(call).items() if name not in later}


def answered_unverified(call: dict[str, Any]) -> list[str]:
    """Open questions that a caller matched by name only gave an answer to:
    still open, with something to read on the callback."""
    _, named = answered_on_callbacks(call)
    return sorted(name for name in open_questions(call) if name in named)


RETURNING = """

They rang back after your earlier call and reached {owner}'s answering assistant, so this call returns theirs: say so
in your opening."""


def return_brief(original: dict[str, Any], said: dict[str, str], owner: str,
                 how: str | None = None, score: float | None = None) -> Brief | None:
    """The brief for ringing back the place a callback came from: the original
    brief with its still-open questions. The caller's words go in caller_said,
    a field of their own: the context stays what the owner's side wrote, and
    nothing a caller said is ever joined to it. None when the original call
    and the callbacks to it leave nothing open."""
    remaining = open_questions(original, said, how, score)
    if not remaining:
        return None
    brief = dict(original["brief"])
    brief["questions"] = remaining
    context = brief.get("context") or ""
    if RING_BACK_MARK in context:
        # with_ring_back() cuts at its own section and writes it again: what is
        # added here has to sit before it, or it is cut with it.
        context = context[:context.index(RING_BACK_MARK)]
    brief["context"] = context + RETURNING.format(owner=owner)
    brief["caller_said"] = {name.removeprefix(CAMPAIGN_PREFIX): value for name, value in said.items()}
    brief["direction"] = "outbound"
    return Brief(**brief)


def returns_allowed(original: dict[str, Any], recent: list[dict[str, Any]], caller: str | None,
                    settings: Settings, now: float | None = None) -> str | None:
    """None if a return call may be proposed, else the limit that stops it.
    recent: calls of the last day or so, any kind."""
    now = now or time.time()
    returns = [c for c in recent if (c.get("links") or {}).get("return_of") and c["created"] > now - 86400]
    if sum(c["links"]["return_of"] == original["id"] for c in returns) >= settings.returns_per_call:
        return "a return call for that call was already proposed"
    if len(returns) >= settings.returns_per_day:
        return f"{settings.returns_per_day} return calls were already proposed in the last day"
    if caller and sum(c["links"].get("caller") == caller for c in returns) >= settings.returns_per_caller:
        return "that caller already caused a return call in the last day"
    return None


# What calls placed before 5 December 2026 carried; replaced when such a call is touched again.
OLD_VOICEMAIL_CLOSING = ('\n\nIf you leave a voicemail message, end it with: "You can ring this number back and I\'ll '
                         'pick up." Give no other number.')

RING_BACK_MARK = "\n\nRinging back: "
RING_BACK = RING_BACK_MARK + (
    "a fallback, never the aim of this call. The aim is the answers, now, from the person on the line. Ask every "
    "question first and take what they can tell you: a rough figure, a range or \"usually yes\" is worth more "
    "than a promise to ring. If they say they'd have to check, first ask whether they can look it up while you "
    "wait, or whether the person who knows is there. Only for what is still open after that, offer once that "
    "they ring back on this same number, the one this call comes from{number}, any time until {until}. Say that "
    "{owner}'s assistant will pick up, and that they only need to say which business they are from and that they "
    "are returning this call. Never open with the offer, never use it to end a call sooner, and don't make it "
    "when they have answered everything. Give no other number. If you leave a voicemail message, end it with the "
    'same offer in one sentence: "You can ring this number back{number_said} until {until} and I\'ll pick up."')
NUMBER = (" ({number}; say it only if they ask or are writing it down. However you write it, it is read out "
          "digit by digit)")
DIGIT_WORDS = dict(zip("0123456789+", "zero one two three four five six seven eight nine plus".split()))
# Something in a sentence that could be a phone number: digits with the usual
# spaces, brackets, dots and hyphens, perhaps a + in front.
NUMBER_LIKE = re.compile(r"(?<![\w+])\+?\(?\d[\d ().\-]{4,}\d(?!\w)")


def spoken_digits(grouped: str) -> str:
    """"02 5550 0199" as the voice should say it: "zero two, five five five
    zero, zero one nine nine". Piper reads a group of four digits as a
    quantity ("nine thousand and forty-three"), which nobody can dial."""
    groups = [" ".join(DIGIT_WORDS[ch] for ch in group if ch in DIGIT_WORDS) for group in (grouped or "").split()]
    return ", ".join(g for g in groups if g)


class OwnNumber:
    """Our number as callees see it (CALLBACK_NUMBER), recognised in a sentence
    however it is written and said digit by digit in the right groups.

    People, and models, write one number three ways: national ("02 5550 0199",
    "(02) 5550 0199", "0255500199"), international ("+61 2 5550 0199",
    "+61255500199", "61 2 5550 0199") and bare, without its area code
    ("5550 0199"). All are the same number. Where the digits are split is not
    ours to guess: the numbering plan says, and the phonenumbers library knows
    it per country. A number it can't place is kept in the groups it was
    configured in and recognised only by its digits."""

    def __init__(self, number: str, country: str = "AU", local_area_code: str = ""):
        self.country = (country or "AU").upper()
        self.area = re.sub(r"\D", "", local_area_code or "")
        self.configured = " ".join((number or "").split())
        self.parsed = self._parse(self.configured)
        if self.parsed is not None:
            national = phonenumbers.format_number(self.parsed, PhoneNumberFormat.NATIONAL)
            self.national = " ".join(re.sub(r"[^\d ]", " ", national).split())
            self.international = phonenumbers.format_number(self.parsed, PhoneNumberFormat.INTERNATIONAL)
            self.international = " ".join(re.sub(r"[^\d+ ]", " ", self.international).split())
        else:
            self.national = self.international = " ".join(re.sub(r"[^\d+ ]", " ", self.configured).split())
        self.digits = re.sub(r"\D", "", self.configured)

    def __bool__(self) -> bool:
        return bool(self.digits)

    def _parse(self, text: str):
        digits = re.sub(r"[^\d+]", "", text or "")
        tries = [digits]
        if not digits.startswith(("+", "0")):
            tries.append("+" + digits)  # "61 2 5550 0199": international, the + left off
            if self.area:
                tries.append(self.area + digits)  # "5550 0199": no area code
        for candidate in tries:
            try:
                parsed = phonenumbers.parse(candidate, self.country)
            except phonenumbers.NumberParseException:
                continue
            if phonenumbers.is_valid_number(parsed):
                return parsed
        return None

    def _is_ours(self, text: str) -> bool:
        if self.parsed is None:
            return re.sub(r"\D", "", text) == self.digits
        other = self._parse(text)
        return other is not None and (other.country_code, other.national_number) == (
            self.parsed.country_code, self.parsed.national_number)

    def written(self) -> str:
        """For the brief: the national form, as someone in the same country dials it."""
        return self.national

    def spoken(self, international: bool = False) -> str:
        return spoken_digits(self.international if international else self.national)

    def read_out(self, text: str) -> str:
        """The sentence with our number, wherever and however it is written,
        replaced by its digits as words. Other numbers are left alone."""
        if not self:
            return text

        def replace(match: re.Match) -> str:
            found = match.group(0)
            if not self._is_ours(found):
                return found
            digits = re.sub(r"\D", "", found)
            abroad = found.lstrip("(").startswith("+") or (
                self.parsed is not None and digits.startswith(str(self.parsed.country_code))
                and not digits.startswith("0"))
            return self.spoken(international=abroad)

        return NUMBER_LIKE.sub(replace, text)


def until_spoken(closes: float, zone: str) -> str:
    """Until when a callback is still taken, as said aloud: "1 pm on Saturday
    12 December". The hour, rounded down: "until Saturday" for a campaign
    that closes at ten that morning promises most of a day that isn't there.
    A campaign that closes before nine ends, for a caller, the evening
    before, and that whole day is theirs: "Friday 11 December"."""
    last = datetime.fromtimestamp(closes, ZoneInfo(zone))
    if last.hour < 9:
        last -= timedelta(days=1)
        return f"{last.strftime('%A')} {last.day} {last.strftime('%B')}"
    hour = f"{last.hour % 12 or 12} {'am' if last.hour < 12 else 'pm'}"
    return f"{hour} on {last.strftime('%A')} {last.day} {last.strftime('%B')}"


def with_ring_back(context: str, campaign: Campaign, owner: str, zone: str, number: str = "") -> str:
    """A campaign call's context with the offer to ring back in it, once. Only
    for calls that show our number: nobody can ring back a number they can't see.
    number: ours as the callee sees it (CALLBACK_NUMBER), if the server was told.
    The PBX can't say what it is: the provider decides what is shown. Without
    it the agent says "this number" and relies on their phone showing it; a
    voicemail then has no number in it."""
    context = (context or "").replace(OLD_VOICEMAIL_CLOSING, "")
    if RING_BACK_MARK in context:
        context = context[:context.index(RING_BACK_MARK)]  # the campaign's last day may have changed
    number = " ".join((number or "").split())
    return context + RING_BACK.format(until=until_spoken(campaign.closes, zone), owner=owner,
                                      number=NUMBER.format(number=number) if number else "",
                                      number_said=f", {number}," if number else "")


def from_row(row: dict[str, Any]) -> Campaign:
    return Campaign(**row)
