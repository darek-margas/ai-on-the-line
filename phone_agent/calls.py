# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Darek Margas. See NOTICE.
"""Call lifecycle: queue, dial through ARI, hand the answered call to a CallSession."""

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from . import audiosocket as ass
from .ami import Ami
from . import campaigns
from .ari import Ari, AriEvents, Dialled, forwarded_text
from .campaigns import Campaign
from .config import Config
from .db import Database
from .dialog import Brief, Dialog
from .dialing import dial_digits, dial_string, hides_number, is_extension, normalize_number, number_identity
from .inbound import PROFILES
from .level import level_recording
from .notify import email_call, wants_email
from .session import (BEAR_WITH_ME, FILLERS, RECORDING_NOTICE, CallSession, opening_lines, split_sentences,
                      unavailable_line)
from .speech import Speech

log = logging.getLogger(__name__)

SLOW_SAVE_SECONDS = 0.02  # one audio frame

FINAL_STATUSES = {"finished", "not_answered", "failed", "cancelled"}


# Hang-up causes (Q.850 numbers, as Asterisk reports them) in plain words.
HANGUP_CAUSES = {
    1: "the number is not in service",
    3: "the network has no route to that number",
    17: "the line was busy",
    18: "it rang and nobody answered",
    19: "it rang and nobody answered",
    20: "the phone is switched off or out of coverage",
    21: "the call was rejected",
    22: "the number has changed",
    27: "the destination is out of order",
    28: "the number is not valid or not complete",
    34: "the network could not carry the call (congestion)",
    38: "the network is out of order",
    41: "the network failed for the moment",
    42: "the network could not carry the call (congestion)",
    44: "the network could not carry the call (congestion)",
    58: "the network could not carry the call",
    127: "their network ended the call without giving a reason",
}
DIAL_STATUSES = {
    "BUSY": "the line was busy",
    "NOANSWER": "it rang and nobody answered",
    "CONGESTION": "the network could not carry the call (congestion)",
    "CHANUNAVAIL": "the line or number could not be reached",
}


def how_it_ended(seconds: float, ring_timeout: int, dialled: Dialled | None = None) -> str:
    """A note for a call that never connected.

    With the PBX's events (dialled) it gives the reason the PBX or the network
    gave. Without them it says what the timing shows and no more: a phone that
    rings until we give up is different from a call the other side ends early."""
    if dialled is not None and dialled.seen:
        cause, status = dialled.cause, dialled.status
        reported = ", ".join(part for part in (
            f"dial status {status}" if status else "",
            f"hang-up cause {cause[0]} ({cause[1] or 'no text'})" if cause else "",
        ) if part)
        reason = (HANGUP_CAUSES.get(cause[0]) if cause else None) or DIAL_STATUSES.get(status)
        if seconds >= ring_timeout and (not reason or "nobody answered" in reason):
            reason = None  # we gave up: the plain sentence below says it better
        before = (" Their phone was ringing before that." if dialled.rang else
                  " Audio came back before that: a ring tone or an announcement from their side."
                  if dialled.early_audio else "")
        if reason:
            return (f"Not connected: {reason}, {round(seconds)} seconds after dialling.{before}"
                    + (f" The PBX reported {reported}." if reported else ""))
        if reported:
            return how_it_ended(seconds, ring_timeout) + f" The PBX reported {reported}."
    if seconds >= ring_timeout:
        return f"Rang for {ring_timeout} seconds with no answer."
    return (f"Not connected: the call was ended from their side after {round(seconds)} seconds, before the "
            f"{ring_timeout} seconds of ringing we allow. Busy, switched off, rejected by the network, or "
            "their network stopped the ringing early.")


PENDING_STATUSES = {"awaiting_approval", "scheduled"}  # not dialling yet, hold no slot
# Hang-up causes that end the retries: trying again reaches the same thing.
NO_SUCH_NUMBER = {1, 22, 28}  # unallocated, changed, not valid
NETWORK_REFUSALS = {21, 27, 34, 38, 41, 42, 44, 58}  # twice running with the same one: stop


def retry_stop(attempts: list[dict[str, Any]]) -> str | None:
    """Why a call that didn't connect should not be tried again, or None."""
    causes = [a.get("cause") for a in attempts]
    if causes and causes[-1] in NO_SUCH_NUMBER:
        return HANGUP_CAUSES.get(causes[-1], "the number can't be reached")
    if len(causes) > 1 and causes[-1] == causes[-2] and causes[-1] in NETWORK_REFUSALS:
        return "the network gave the same refusal twice running"
    return None
INBOUND_CONNECT_SECONDS = 30  # registered incoming call whose audio never arrives
AUDIOSOCKET_HELLO_SECONDS = 5  # Asterisk sends the call's UUID at once; a silent socket isn't Asterisk
# Only these may take an AudioSocket connection: an outbound call we dialled or an
# incoming call the PBX registered. Anything else is late (the call already
# ended) or forged.
CONNECTABLE_STATUSES = {"dialing", "ringing"}
WARM_UP_SECONDS = 300  # a cold Ollama load takes minutes; longer than this, it's stuck
COLD_STT_SECONDS = 2.0  # half a second of silence takes a warm Whisper a fraction of this


@dataclass
class CallState:
    id: str
    phone: str
    brief: Brief
    owner: str
    db: Database
    created: float = field(default_factory=time.time)
    status: str = "queued"
    outcome: str | None = None
    answers: dict[str, str] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    transcript: list[tuple[str, str]] = field(default_factory=list)
    # Seconds from the start of the call to each transcript line (approximate).
    timings: list[float | None] = field(default_factory=list)
    channel_id: str | None = None
    recording: str | None = None
    started: float | None = None
    ended: float | None = None
    error: str | None = None
    # run_at, zone, ignore_hours (calling-hours check), approval: "not_needed" |
    # "needed" | "approved" | "rejected", approval_note, approved_at.
    # retries (left), retry_minutes, attempts: [{at, note, cause}] when the call
    # was placed with retries.
    schedule: dict[str, Any] = field(default_factory=dict)
    campaign: str | None = None  # placed for this campaign, or it was live when the call came in
    # callback_of / match (an incoming call), callbacks (the call it belongs to),
    # return_of / return_for / caller (a proposed return call). See campaigns.py.
    links: dict[str, Any] = field(default_factory=dict)
    # For each answer, the transcript lines (1-based) after which it was set or
    # changed: the other side's line the model had just heard.
    sources: dict[str, list[int]] = field(default_factory=dict)
    last_cause: int | None = None  # hang-up cause of the last attempt that didn't connect
    wake: asyncio.Event = field(default_factory=asyncio.Event)  # approved, rejected or cancelled
    connected: asyncio.Event = field(default_factory=asyncio.Event)
    conversation_over: asyncio.Event = field(default_factory=asyncio.Event)
    done: asyncio.Event = field(default_factory=asyncio.Event)  # final state saved
    dialog_down: bool = False  # the model failed: apologise and end instead of trying again
    # The owner hung up or cancelled. Separate from outcome, which is written
    # once: a call that already has one (the model said goodbye) still stops.
    cancel_requested: bool = False
    unsaved: bool = False  # the last save failed: the record is only in memory

    def add_transcript(self, who: str, text: str, at: float | None = None) -> bool:
        """at: when the line was said (time.time()), if not now. A line that began
        before our latest lines started (it took a while to transcribe) goes in
        before them, where it was said. True if it did."""
        when = round((at or time.time()) - self.started, 1) if self.started else None
        i = len(self.transcript)
        if at is not None and when is not None:
            while (i > 0 and self.transcript[i - 1][0] == "agent"
                   and self.timings[i - 1] is not None and self.timings[i - 1] > when):
                i -= 1
        self.transcript.insert(i, (who, text))
        self.timings.insert(i, when)
        if i < len(self.transcript) - 1:  # went in before later lines: their numbers moved
            self.sources = {name: [n + 1 if n > i else n for n in lines] for name, lines in self.sources.items()}
        self.changed()
        return i < len(self.transcript) - 1

    def mark_interrupted(self) -> None:
        for i in range(len(self.transcript) - 1, -1, -1):
            who, text = self.transcript[i]
            if who == "agent":
                if not text.endswith("[interrupted]"):
                    self.transcript[i] = (who, text + " [interrupted]")
                break

    def set_answers(self, answers: dict[str, str]) -> None:
        """Take the model's answers for this turn, noting for each one that is
        new or changed which line of the other side it had just heard."""
        heard = next((n for n in range(len(self.transcript), 0, -1) if self.transcript[n - 1][0] == "callee"), None)
        for name, value in answers.items():
            if heard and self.answers.get(name) != value:
                lines = self.sources.setdefault(name, [])
                if heard not in lines:
                    lines.append(heard)
        self.answers.update(answers)

    def set_outcome(self, outcome: str) -> None:
        if self.outcome is None:
            self.outcome = outcome

    def changed(self) -> None:
        t0 = time.monotonic()
        try:
            self.db.save_call(self.to_row())
        except Exception:
            # A full disk or a broken database must not stop a call or its
            # clean-up: the line and the slot are given back whatever happens
            # to the record.
            if not self.unsaved:
                log.exception("call %s: couldn't save it; its record stays in memory until a restart", self.id)
            self.unsaved = True
            return
        if self.unsaved:
            log.warning("call %s: saved again", self.id)
            self.unsaved = False
        took = time.monotonic() - t0
        if took > SLOW_SAVE_SECONDS:
            # Saved on the event loop: a slow disk under DATA_DIR is heard as a gap in a live call.
            log.warning("call %s: saving took %.0f ms; is DATA_DIR on slow storage?", self.id, took * 1000)

    def to_row(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "created": self.created,
            "phone": self.phone,
            "callee": self.brief.callee,
            "brief": self.brief.to_dict(),
            "status": self.status,
            "outcome": self.outcome,
            "answers": self.answers,
            "notes": self.notes,
            "transcript": self.transcript,
            "timings": self.timings,
            "recording": self.recording,
            "started": self.started,
            "ended": self.ended,
            "error": self.error,
            "schedule": self.schedule,
            "campaign": self.campaign,
            "links": self.links,
            "sources": self.sources,
        }


class CallManager:
    def __init__(self, cfg: Config, db: Database, speech: Speech, dialog: Dialog, ari: Ari,
                 inbound_dialog: Dialog | None = None):
        self.cfg = cfg
        self.db = db
        self.speech = speech
        self.dialog = dialog
        self.inbound_dialog = inbound_dialog or dialog  # INBOUND_DIALOG_LLM, if set
        self.ari = ari
        self.ami = Ami(cfg.ami_url, cfg.ami_user, cfg.ami_password) if cfg.ami_url else None
        self.owner_lines: dict[str, asyncio.Future] = {}  # the owner being rung for a call: leg id -> their line
        self.events: AriEvents | None = None  # the PBX's event stream, when the server has started one
        self.calls: dict[str, CallState] = {}
        self._slots = asyncio.Semaphore(cfg.max_concurrent_calls)
        self._tasks: set[asyncio.Task] = set()

    @property
    def can_hide_number(self) -> bool:
        return bool(self.cfg.dial_hidden_endpoint or self.cfg.dial_rules.hide_number_prefix)

    def hides_number(self, phone: str, asked: bool | None = None) -> bool:
        """Whether a call to this number goes out without our caller ID: as the
        call asked, else by the number's type (DIAL_HIDE_NUMBER_FOR). Never when
        the server has no way to hide it."""
        if not self.can_hide_number:
            return False
        return hides_number(phone, self.cfg.dial_rules) if asked is None else asked

    def start_call(self, phone: str, brief: Brief, run_at: float | None = None, zone: str | None = None,
                   ignore_hours: bool = False, approved_by: str | None = None,
                   max_seconds: int | None = None, hide_number: bool | None = None,
                   campaign: str | None = None, links: dict[str, Any] | None = None,
                   must_approve: bool = False, retries: int = 0, retry_minutes: int = 30) -> CallState:
        """Queue an outgoing call. It may first wait for the owner's approval
        (CALL_APPROVAL) and for run_at. approved_by: who already approved it.
        max_seconds: this call's time limit, if not MAX_CALL_SECONDS.
        hide_number: withhold our caller ID or show it; None: by the number's type.
        campaign: the open campaign it belongs to. must_approve: wait for the
        owner even if the number was approved before (a proposed return call).
        retries: dial again this many times, retry_minutes apart, if it doesn't connect."""
        normalize_number(phone, self.cfg.dial_rules)  # refuse before queueing
        if brief.transfer_to:
            target = self.handover_target(brief.transfer_to)
            if target is None or brief.direction == "inbound":
                raise ValueError(self.no_such_phone(brief.transfer_to))
            brief.transfer_to = target[0]  # kept by id: a phone renamed later is still the same phone
        if hide_number and not self.can_hide_number:
            raise ValueError("can't hide the number: this server has no DIAL_HIDE_NUMBER_ENDPOINT or "
                             "DIAL_HIDE_NUMBER_PREFIX set")
        if campaign is not None:
            belongs = self.get_campaign(campaign)
            if belongs is None or not belongs.is_open():
                raise ValueError(f"campaign {campaign} isn't open")
            brief.may_share = brief.may_share + [item for item in belongs.may_share if item not in brief.may_share]
            if not self.hides_number(phone, hide_number):  # they can only ring back a number they can see
                brief.context = campaigns.with_ring_back(brief.context, belongs, self.cfg.owner_name,
                                                         zone or self.cfg.timezone, self.own_number.written())
        why = None if must_approve else approved_by or self.auto_approval(phone)
        call = CallState(id=str(uuid.uuid4()), phone=phone, brief=brief, owner=self.cfg.owner_name, db=self.db,
                         campaign=campaign, links=dict(links or {}))
        call.schedule = {
            "run_at": run_at,
            "zone": zone or self.cfg.timezone,
            "ignore_hours": ignore_hours,
            "approval": "not_needed" if why else "needed",
            "approval_note": why or "",
            "max_seconds": max_seconds,
            "hide_number": hide_number,
        }
        if retries > 0:
            call.schedule.update(retries=retries, retry_minutes=retry_minutes, attempts=[])
        call.status = "awaiting_approval" if not why else "scheduled" if run_at and run_at > time.time() else "queued"
        self.calls[call.id] = call
        call.changed()
        if call.unsaved:
            del self.calls[call.id]
            raise RuntimeError("can't save calls (see the agent's log): not placing one whose result would be lost")
        self._spawn(call)
        return call

    def _spawn(self, call: CallState) -> None:
        task = asyncio.create_task(self._run(call))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # Campaigns (campaigns.py)

    @property
    def own_number(self) -> campaigns.OwnNumber:
        rules = self.cfg.dial_rules
        return campaigns.OwnNumber(self.cfg.callback_number, rules.country, rules.local_area_code)

    def callback_settings(self) -> campaigns.Settings:
        cfg = self.cfg
        return campaigns.Settings(
            threshold=cfg.callback_threshold, margin=cfg.callback_margin, aliases=cfg.callback_aliases or {},
            never=campaigns.NEVER_RING_BACK if cfg.callback_never is None else tuple(cfg.callback_never),
            never_types=tuple(cfg.callback_never_types or ()),
            returns_per_call=cfg.callback_returns_per_call, returns_per_day=cfg.callback_returns_per_day,
            returns_per_caller=cfg.callback_returns_per_caller)

    def get_campaign(self, campaign_id: str) -> Campaign | None:
        row = self.db.get_campaign(campaign_id)
        return campaigns.from_row(row) if row else None

    def open_campaign_now(self) -> Campaign | None:
        """The campaign that is open, approved or not. One at a time."""
        rows = self.db.open_campaigns(time.time())
        return campaigns.from_row(rows[0]) if rows else None

    def live_campaign(self) -> Campaign | None:
        campaign = self.open_campaign_now()
        return campaign if campaign and campaign.is_live() else None

    def expects_caller(self, caller: str) -> bool:
        """Whether this number was rung by the campaign that is live now: its
        owner may be ringing back, and was told the assistant would pick up."""
        campaign = self.live_campaign()
        return bool(campaign) and campaigns.was_rung(self.campaign_calls(campaign.id), caller, self.cfg.dial_rules)

    def open_campaign(self, name: str, purpose: str, days: float, questions: dict[str, str], may_share: list[str],
                      incoming_share: list[str], approved_by: str | None = None) -> Campaign:
        """ValueError if one is already open or the window is out of range.
        Until the owner approves it (unless approval is off) calls can be placed
        for it, but incoming calls are not told about it."""
        current = self.open_campaign_now()
        if current is not None:
            raise ValueError(f"campaign {current.name!r} is still open; close it first. One campaign at a time: "
                             "two would put two purposes in front of every caller.")
        if not name.strip() or not purpose.strip():
            raise ValueError("a campaign needs a name and a purpose")
        if not 0 < days <= self.cfg.campaign_max_days:
            raise ValueError(f"days must be between 0 and {self.cfg.campaign_max_days} (CAMPAIGN_MAX_DAYS)")
        campaign = campaigns.new_campaign(name, purpose, days, questions, may_share, incoming_share,
                                          approved=bool(approved_by) or self.cfg.call_approval == "off")
        self.db.save_campaign(campaign.to_row())
        return campaign

    def approve_campaign(self, campaign_id: str) -> bool:
        campaign = self.get_campaign(campaign_id)
        if campaign is None or not campaign.is_open() or campaign.approved is not None:
            return False
        campaign.approved = time.time()
        self.db.save_campaign(campaign.to_row())
        return True

    def close_campaign(self, campaign_id: str) -> bool:
        campaign = self.get_campaign(campaign_id)
        if campaign is None or campaign.closed is not None:
            return False
        campaign.closed = time.time()
        self.db.save_campaign(campaign.to_row())
        self._ring_back_changed(campaign)
        return True

    def set_campaign_end(self, campaign_id: str, closes: float, by_owner: bool = False) -> Campaign:
        """Move a campaign's end: later, earlier, or open again after it ran out.
        ValueError says why not. A client stays within CAMPAIGN_MAX_DAYS of the
        day the campaign was opened, the longest window the owner could have
        approved; the owner may go that far from now. To end it at once there
        is close_campaign, and a campaign closed by hand stays closed."""
        campaign = self.get_campaign(campaign_id)
        if campaign is None:
            raise ValueError(f"no campaign {campaign_id}")
        if campaign.closed is not None:
            raise ValueError("it was closed, and a closed campaign stays closed: open a new one")
        now = time.time()
        if closes <= now:
            raise ValueError("the new end has to be in the future; to end it now, close it")
        days = self.cfg.campaign_max_days
        if closes > (now if by_owner else campaign.created) + days * 86400:
            raise ValueError(f"that is more than {days} days (CAMPAIGN_MAX_DAYS) from "
                             + ("now" if by_owner else "when it was opened; the owner can go further on its page"))
        current = self.open_campaign_now()
        if current is not None and current.id != campaign.id:
            raise ValueError(f"campaign {current.name!r} is open; one campaign at a time")
        campaign.closes = closes
        self.db.save_campaign(campaign.to_row())
        self._ring_back_changed(campaign)
        return campaign

    def _ring_back_changed(self, campaign: Campaign) -> None:
        """Calls of the campaign that haven't been dialled tell the callee until
        when they can ring back. Give them the new date, or take the offer out
        once nobody answering would know what the call was about."""
        for call in self.calls.values():
            context = call.brief.context or ""
            if (call.campaign != campaign.id or call.status not in PENDING_STATUSES or call.channel_id
                    or campaigns.RING_BACK_MARK not in context):
                continue
            if campaign.is_open():
                call.brief.context = campaigns.with_ring_back(
                    context, campaign, self.cfg.owner_name, call.schedule.get("zone") or self.cfg.timezone,
                    self.own_number.written())
            else:
                call.brief.context = context[:context.index(campaigns.RING_BACK_MARK)]
            call.changed()

    def add_to_campaign(self, campaign_id: str, call_id: str) -> str | None:
        """Put a call that hasn't been dialled into a campaign, as if it had been
        placed for it. None if done, else why not. The campaign has to be
        approved: its share list goes into a call the owner may have approved
        already."""
        campaign = self.get_campaign(campaign_id)
        if campaign is None or not campaign.is_live():
            return f"campaign {campaign_id} isn't open and approved"
        call = self.calls.get(call_id)
        if call is None or call.status not in PENDING_STATUSES or call.channel_id:
            return "only a call that is scheduled or waiting for approval can be added"
        if call.brief.direction != "outbound" or call.links.get("return_of"):
            return "only a call placed by a client can be added, not a return call"
        if call.campaign not in (None, campaign_id):
            return f"it already belongs to campaign {call.campaign}"
        # A call already in it is brought up to date: the same lines, never twice.
        brief = call.brief
        brief.may_share = brief.may_share + [item for item in campaign.may_share if item not in brief.may_share]
        if not self.hides_number(call.phone, call.schedule.get("hide_number")):
            brief.context = campaigns.with_ring_back(brief.context, campaign, self.cfg.owner_name,
                                                     call.schedule.get("zone") or self.cfg.timezone,
                                                     self.own_number.written())
        call.campaign = campaign_id
        call.changed()
        return None

    def campaign_calls(self, campaign_id: str) -> list[dict[str, Any]]:
        """A campaign's calls, oldest first; a call still held in memory as it is now."""
        return [self.calls[row["id"]].to_row() if row["id"] in self.calls else row
                for row in self.db.campaign_calls(campaign_id)]

    def _link(self, call_id: str, change) -> None:
        """Change a call's links where it is stored and, if we still hold the
        call in memory, there too: the pages read the copy in memory first."""
        self.db.update_links(call_id, change)
        held = self.calls.get(call_id)
        if held is not None:
            change(held.links)

    def handle_callback(self, row: dict[str, Any]) -> dict[str, Any]:
        """An incoming call has ended while a campaign was live: find the call it
        returns, attach what the caller said to it, and propose a return call if
        that call left questions open. Code only: no model reads the caller's
        words here, and the number rung back is the one dialled before, never
        the one that rang in. Returns what it did, for the log and the tests."""
        if not self.cfg.callbacks:
            return {"matched": None, "why": "CALLBACKS is off"}
        campaign = self.get_campaign(row["campaign"])
        if campaign is None:
            return {"matched": None, "why": "no such campaign"}
        answers = row.get("answers") or {}
        settings = self.callback_settings()
        placed = self.db.campaign_calls(campaign.id)
        match = campaigns.match_callback(placed, row["phone"], str(answers.get("organisation") or ""),
                                         self.cfg.dial_rules, settings, arrived=row.get("created"))
        if match is None:
            log.info("call %s: no call in campaign %s matches it", row["id"], campaign.id[:8])
            return {"matched": None, "why": "no match"}
        original = match.call
        said = campaigns.what_they_said(answers, campaign.questions)
        self._link(row["id"], lambda links: links.update(
            callback_of=original["id"], match=match.how, score=match.score))
        entry = {"call": row["id"], "at": row.get("ended") or time.time(), "how": match.how, "score": match.score,
                 "said": said}
        # Handling the same incoming call twice leaves one entry, the later one.
        self._link(original["id"], lambda links: links.update(
            callbacks=[b for b in links.get("callbacks") or [] if b.get("call") != row["id"]] + [entry]))
        log.info("call %s: returns call %s (by %s)", row["id"], original["id"], match.how)
        result = {"matched": original["id"], "how": match.how, "score": match.score, "return_call": None}
        for earlier in placed:
            if (earlier.get("links") or {}).get("return_for") == row["id"]:
                result.update(return_call=earlier["id"], why="this incoming call was handled before")
                return result

        if not campaign.is_open():
            result["why"] = "the campaign has closed"
            return result
        if self.cfg.call_approval == "off":
            # Nobody would look at a call that a stranger's ring caused. The
            # callback is on the campaign; whoever reads it can place the call.
            result["why"] = "CALL_APPROVAL is off, so no call is placed without being asked for"
            return result
        if original["status"] not in FINAL_STATUSES:
            result["why"] = "the original call hasn't ended yet"
            return result
        brief = campaigns.return_brief(original, said, self.cfg.owner_name, match.how, match.score)
        if brief is None:
            result["why"] = "that call and the callbacks to it leave no question open"
            return result
        try:
            caller = number_identity(row["phone"], self.cfg.dial_rules)
        except ValueError:
            caller = "withheld"  # or not a number we would dial: one shared count, not none
        limit = campaigns.returns_allowed(original, self.db.calls_since(time.time() - 86400), caller, settings)
        if limit:
            log.info("call %s: no return call proposed: %s", row["id"], limit)
            result["why"] = limit
            return result
        schedule = original.get("schedule") or {}
        try:
            proposed = self.start_call(
                original["phone"], brief, zone=schedule.get("zone"), max_seconds=schedule.get("max_seconds"),
                hide_number=schedule.get("hide_number"), campaign=campaign.id, must_approve=True,
                links={"return_of": original["id"], "return_for": row["id"], "caller": caller})
        except (ValueError, RuntimeError) as exc:
            result["why"] = str(exc)
            return result
        log.info("call %s: proposed return call %s to the number dialled before", row["id"], proposed.id)
        result["return_call"] = proposed.id
        return result

    def auto_approval(self, phone: str) -> str | None:
        """Why a call to this number needs no approval, or None if it does."""
        mode = self.cfg.call_approval
        if mode == "off":
            return "approval is off"
        if mode == "all":
            return None
        rules = self.cfg.dial_rules
        if is_extension(phone, rules):
            return "internal extension"
        try:
            # However it was typed: an approval for 02 5550 1234 covers 5550 1234.
            number, dialled = number_identity(phone, rules), normalize_number(phone, rules)
        except ValueError:
            return None
        listed = set()
        for entry in self.cfg.approved_numbers:
            try:
                listed.add(number_identity(entry, rules))
            except ValueError:
                pass
        if number in listed:
            return "in APPROVED_NUMBERS"
        # As dialled too: how a number typed without its area code used to be remembered.
        if self.db.number_approved(number) or self.db.number_approved(dialled):
            return "number approved before"
        return None

    def approve(self, call_id: str, remember: bool = False) -> bool:
        call = self.calls.get(call_id)
        if call is None or call.status != "awaiting_approval":
            return False
        call.schedule.update(approval="approved", approval_note="approved by the owner", approved_at=time.time())
        run_at = call.schedule.get("run_at")
        call.status = "scheduled" if run_at and run_at > time.time() else "queued"
        if remember and self.cfg.call_approval == "new_numbers":
            self.db.approve_number(number_identity(call.phone, self.cfg.dial_rules), call.id)
        call.changed()
        call.wake.set()
        return True

    def reject(self, call_id: str) -> bool:
        call = self.calls.get(call_id)
        if call is None or call.status != "awaiting_approval":
            return False
        call.schedule["approval"] = "rejected"
        call.set_outcome("rejected")
        call.status = "cancelled"
        call.changed()
        call.wake.set()
        return True

    def resume_pending(self) -> int:
        """At start: calls that were waiting for approval or their time wait on."""
        rows = self.db.pending_calls()
        for row in rows:
            call = CallState(id=row["id"], phone=row["phone"], brief=Brief(**row["brief"]), owner=self.cfg.owner_name,
                             db=self.db, created=row["created"], status=row["status"], schedule=row["schedule"] or {},
                             campaign=row.get("campaign"), links=row.get("links") or {},
                             # What earlier attempts left: the next save writes the whole row.
                             notes=row.get("notes") or [], error=row.get("error"))
            self.calls[call.id] = call
            self._spawn(call)
        return len(rows)

    def hours_error(self, phone: str, zone: str, ignore: bool, at: float | None = None) -> str | None:
        """Why the call can't go out at `at` (default now) under CALL_HOURS, or None."""
        if ignore or is_extension(phone, self.cfg.dial_rules):
            return None  # extensions ring any time
        tz = ZoneInfo(zone)
        local = datetime.fromtimestamp(at or time.time(), tz)
        start, end = self.cfg.call_hours
        now = local.strftime("%H:%M")
        # Start after end ("22:00-02:00") means the window runs past midnight.
        if (start <= now < end) if start <= end else (now >= start or now < end):
            return None
        return f"It's {local:%H:%M} {tz.key} for the callee then; calling hours are {start}-{end}."

    async def _go_ahead(self, call: CallState) -> bool:
        """Wait for approval and for run_at. False: rejected, cancelled or expired."""
        while True:
            call.wake.clear()
            if call.status == "cancelled":
                return False
            if call.cancel_requested:
                call.status = "cancelled"
                return False
            now = time.time()
            run_at = call.schedule.get("run_at")
            if call.schedule.get("approval") == "needed":
                deadline = (run_at or call.created) + self.cfg.approval_hours * 3600
                if now >= deadline:
                    call.status = "cancelled"
                    call.set_outcome("expired")
                    call.error = "Nobody approved it in time."
                    return False
                wait = deadline - now
            elif run_at and run_at > now:
                wait = run_at - now
            else:
                return True
            try:
                await asyncio.wait_for(call.wake.wait(), min(wait, 3600))
            except TimeoutError:
                pass

    async def register_inbound(self, call_id: str, caller: str, diverted_from: str, profile: str) -> CallState:
        """The PBX is about to hand us an incoming call: set it up before its
        AudioSocket connects. Independent of outbound calls and their slots."""
        call_id = str(uuid.UUID(call_id))
        if profile not in PROFILES:
            raise ValueError(f"unknown profile {profile!r}")
        active = sum(c.brief.direction == "inbound" and c.status not in FINAL_STATUSES for c in self.calls.values())
        if active >= self.cfg.max_inbound_calls or call_id in self.calls:
            raise RuntimeError("busy")
        if self.db.get_call(call_id) is not None:
            raise ValueError("call id already used")  # never replace an ended call's record
        # The screener hears about a campaign only while one is open and approved.
        live = self.live_campaign()
        brief = PROFILES[profile](
            self.cfg.owner_name, caller, diverted_from, bio=self.cfg.owner_bio, pronouns=self.cfg.owner_pronouns,
            recording_notice=self.cfg.screener_recording_notice, campaign=live,
        )
        call = CallState(id=call_id, phone=caller or "withheld", brief=brief, owner=self.cfg.owner_name, db=self.db,
                         campaign=live.id if live else None)
        call.status = "ringing"
        self.calls[call.id] = call
        call.changed()
        # The greeting plays the moment the audio connects: have it rendered now.
        try:
            for line in [brief.opening_line, BEAR_WITH_ME, unavailable_line(self.cfg.owner_name, True)] + FILLERS:
                for sentence in split_sentences(line):
                    await self.speech.synthesize(sentence)
        except Exception as exc:
            # Give the slot back, or every later caller gets "busy" until a restart.
            call.status = "failed"
            call.error = repr(exc)
            call.ended = time.time()
            call.changed()
            call.done.set()
            self._forget(call)
            raise
        task = asyncio.create_task(self._watch_inbound(call))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return call

    async def _warm_inbound(self, call: CallState) -> None:
        # Warm up while our greeting plays, so their first answer isn't slow.
        model, whisper = await asyncio.gather(
            asyncio.wait_for(self.inbound_dialog.warm_up(call.brief), WARM_UP_SECONDS),
            self.speech.transcribe(bytes(self.speech.rate)), return_exceptions=True)
        if isinstance(model, BaseException) and not call.done.is_set():
            # Out of credit, Ollama down: the caller hears the greeting, then the
            # pre-rendered apology as soon as they speak, not dead air.
            log.warning("call %s: dialog model unavailable: %r", call.id, model)
            call.dialog_down = True
            call.error = f"dialog LLM unavailable: {model!r}"
        if isinstance(whisper, BaseException):
            log.warning("call %s: Whisper warm-up failed: %r", call.id, whisper)

    async def _watch_inbound(self, call: CallState) -> None:
        # Beside the wait for the audio, not before it: a model that takes minutes
        # to load would otherwise hold the line of a call that never connected.
        warming = asyncio.create_task(self._warm_inbound(call))
        self._tasks.add(warming)
        warming.add_done_callback(self._tasks.discard)
        try:
            await asyncio.wait_for(call.connected.wait(), INBOUND_CONNECT_SECONDS)
        except TimeoutError:
            call.status = "failed"
            call.error = "the PBX never connected the audio"
            call.ended = time.time()
            call.changed()
            call.done.set()
            self._forget(call)

    async def keep_stt_warm(self, every: float) -> None:
        """STT_KEEP_WARM_SECONDS. A Whisper that also serves other things can go
        cold after hours without use (ours took 8 s for its next line instead of
        0.3 s). An incoming call warms it up while the greeting plays, which is
        too short for that. Not while a call is on: calls keep it warm themselves."""
        while True:
            if not any(c.status in CONNECTABLE_STATUSES or c.status == "connected" for c in self.calls.values()):
                t0 = time.monotonic()
                try:
                    await self.speech.transcribe(bytes(self.speech.rate))
                except Exception as exc:
                    log.warning("keeping Whisper warm: it didn't answer: %r", exc)
                else:
                    took = time.monotonic() - t0
                    if took > COLD_STT_SECONDS:
                        log.warning("Whisper had gone cold: %.1f s for half a second of silence "
                                    "(every %.0f s may be too far apart)", took, every)
                    else:
                        log.debug("Whisper is warm: %.0f ms", took * 1000)
            await asyncio.sleep(every)

    def get(self, call_id: str) -> dict[str, Any] | None:
        if call_id in self.calls:
            return self.calls[call_id].to_row()
        return self.db.get_call(call_id)

    async def wait(self, call_id: str, seconds: float) -> None:
        call = self.calls.get(call_id)
        if call is None or call.done.is_set():
            return
        try:
            await asyncio.wait_for(call.done.wait(), seconds)
        except TimeoutError:
            pass

    def delete(self, call_id: str) -> bool:
        """Forget a call that has ended: its row, transcript and answers, and
        what was copied from it to the call it returned. A call
        still waiting, queued or on the line can't be deleted; hang it up or
        reject it first. The PBX keeps its own recording."""
        call = self.calls.get(call_id)
        # Wrapped up, not just in a final status: a call still being wrapped up
        # saves itself once more and would bring the deleted row back.
        if call is not None and not call.done.is_set():
            return False
        # What a caller said was copied to the call they rang back about. It
        # goes with their call, and the questions it closed are open again.
        stored = self.db.get_call(call_id)
        returned = ((stored or {}).get("links") or {}).get("callback_of")
        if returned:
            self._link(returned, lambda links: links.update(
                callbacks=[b for b in links.get("callbacks") or [] if b.get("call") != call_id]))
        self.calls.pop(call_id, None)
        return self.db.delete_call(call_id) or call is not None

    async def cancel(self, call_id: str) -> str | None:
        """Cancel a call that hasn't been dialled: waiting for approval, for its
        time, for a retry or for a free line. None if done, else why not."""
        call = self.calls.get(call_id)
        if call is None or call.status in FINAL_STATUSES:
            return "no such call waiting: it has ended or never existed"
        if call.status not in PENDING_STATUSES | {"queued"} or call.channel_id:
            return "it is being dialled or is on the line: use hang_up"
        call.set_outcome("cancelled")
        await self.hang_up(call_id)
        return None

    async def hang_up(self, call_id: str) -> bool:
        call = self.calls.get(call_id)
        if call is None or call.status in FINAL_STATUSES:
            return False
        call.cancel_requested = True
        call.set_outcome("hung_up_by_owner")
        call.wake.set()  # stops a call that's waiting for approval or its time
        if call.channel_id:
            await self.ari.hangup(call.channel_id)
        # A call still queued or warming up is stopped by _run before it dials.
        return True

    async def _run(self, call: CallState) -> None:
        try:
            while True:
                if not await self._go_ahead(call):
                    return
                if call.status != "queued":
                    call.status = "queued"
                    call.changed()
                if self._too_late(call):
                    return
                if not await self._take_slot(call):
                    return  # cancelled while it waited for a free line
                try:
                    await self._dial(call)
                finally:
                    self._slots.release()
                if not self._try_again(call):
                    return
        except Exception as exc:
            log.exception("call %s failed", call.id)
            call.status = "failed"
            call.error = call.error or repr(exc)
            if call.channel_id and not call.connected.is_set():
                # Don't leave the PBX ringing someone we've given up on.
                try:
                    await self.ari.hangup(call.channel_id)
                except Exception:
                    log.warning("call %s: couldn't hang up its channel after the failure", call.id, exc_info=True)
        finally:
            if call.status not in FINAL_STATUSES:
                # Stopped by the owner before anyone was on the line: no conversation.
                call.status = "cancelled" if call.cancel_requested and not call.connected.is_set() else "finished"
            call.ended = time.time()
            call.changed()
            call.done.set()
            if call.connected.is_set():
                self._email(call)
            self._forget(call)

    def _try_again(self, call: CallState) -> bool:
        """After an attempt of a call placed with retries: if it didn't connect
        and another try is due, put the same call back to wait for it. A call
        that connected, voicemail included, is never tried again."""
        s = call.schedule
        if "attempts" not in s or call.status != "not_answered" or call.cancel_requested:
            return False
        note = next((n for n in reversed(call.notes) if n.startswith(("Not connected", "Rang for"))), "")
        s["attempts"].append({"at": time.time(), "note": note, "cause": call.last_cause})
        left = s.get("retries") or 0
        if left <= 0:
            return False
        due = time.time() + (s.get("retry_minutes") or 30) * 60
        stop = retry_stop(s["attempts"]) or self.hours_error(
            call.phone, s.get("zone") or self.cfg.timezone, bool(s.get("ignore_hours")), due)
        if stop:
            s["retries"] = 0
            call.notes.append(f"Not tried again: {stop}")
            return False
        s.update(retries=left - 1, run_at=due)
        call.status, call.outcome, call.channel_id, call.last_cause = "scheduled", None, None, None
        log.info("call %s: attempt %d didn't connect, trying again in %d minutes", call.id, len(s["attempts"]),
                 s.get("retry_minutes") or 30)
        call.changed()
        return True

    async def _take_slot(self, call: CallState) -> bool:
        """Wait for a free outgoing line. False if the owner cancels the call
        meanwhile: it gives the line up without warming anything up."""
        acquire = asyncio.ensure_future(self._slots.acquire())
        try:
            while not acquire.done() and not call.cancel_requested:
                call.wake.clear()
                wake = asyncio.ensure_future(call.wake.wait())
                try:
                    await asyncio.wait({acquire, wake}, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    wake.cancel()
        except BaseException:
            # We're being cancelled ourselves. The acquire may have just won a
            # line that nobody would release: give it back.
            self._give_back(acquire)
            raise
        if call.cancel_requested or not acquire.done():
            self._give_back(acquire)
            return False
        return True

    def _give_back(self, acquire: asyncio.Future) -> None:
        """Undo a line request: release it if it was granted, else withdraw it."""
        if not acquire.done():
            acquire.cancel()  # Semaphore.acquire passes a wake-up it can't use on
        elif not acquire.cancelled() and acquire.exception() is None:
            self._slots.release()

    def _forget(self, call: CallState) -> None:
        """An ended call lives in SQLite only; get() reads it from there. One
        that couldn't be saved stays here, or its result would be gone."""
        if self.calls.get(call.id) is call and not call.unsaved:
            del self.calls[call.id]

    async def _dial(self, call: CallState) -> None:
        """Holding a line: warm up, dial, and wait for the conversation to end."""
        # Wake the LLM and Whisper and pre-render both openings before
        # dialing, so the callee never waits on a cold start.
        try:
            await asyncio.wait_for(self.dialog.warm_up(call.brief), WARM_UP_SECONDS)
        except Exception as exc:
            # Out of credit, Ollama down or stuck: don't ring someone only to
            # apologise and hang up.
            log.warning("call %s: dialog model unavailable, not dialling: %r", call.id, exc)
            call.status = "failed"
            call.error = f"dialog LLM unavailable, not dialled: {exc!r}"
            return
        try:
            await self.speech.transcribe(bytes(self.speech.rate))  # 0.5 s of silence
        except Exception:
            log.warning("call %s: Whisper warm-up failed, calling anyway", call.id, exc_info=True)
        notice = [RECORDING_NOTICE] if call.brief.recording_notice else []
        gone = [BEAR_WITH_ME, unavailable_line(call.owner, False)]
        for line in opening_lines(call.brief.opening_line) + FILLERS + notice + gone:
            for sentence in split_sentences(line):  # as _say will ask for them
                await self.speech.synthesize(sentence)
        if call.cancel_requested:
            return  # cancelled while warming up: never dial
        # Again: it may have waited a long time for a slot.
        if self._too_late(call):
            return
        call.status = "dialing"
        call.schedule["dialled"] = time.time()  # a callback can only belong to a call that went out
        call.schedule.pop("forwarded", None)  # an earlier attempt's
        # Our id for the channel, chosen before the request: if the reply is lost,
        # the PBX may be dialling anyway, and this is what hangs it up.
        call.channel_id = str(uuid.uuid4())
        call.changed()
        hide = self.hides_number(call.phone, call.schedule.get("hide_number"))
        # A context on the PBX that marks the call private, or else a dial prefix.
        endpoint = self.cfg.dial_hidden_endpoint if hide and self.cfg.dial_hidden_endpoint else self.cfg.dial_endpoint
        number = dial_string(call.phone, self.cfg.dial_rules, hide and endpoint == self.cfg.dial_endpoint)
        if hide:
            log.info("call %s: dialling with our caller ID withheld", call.id)
        dialled_at = time.monotonic()
        dialled = self.events.watch(call.channel_id) if self.events else None
        try:
            await self.ari.originate(
                endpoint.format(number=number),
                call.id,
                self.cfg.caller_id,
                self.cfg.audiosocket_advertise,
                self.cfg.ring_timeout_seconds,
                channel_id=call.channel_id,
            )
            if call.cancel_requested:
                await self.ari.hangup(call.channel_id)  # cancelled while the dial request was in flight
                return
            answered = await self._wait_connected(call)
        except Exception:
            if not call.connected.is_set():
                raise
            # The audio is up, so the PBX did dial whatever ARI said. Keep the
            # line and the call until the conversation ends.
            log.warning("call %s: ARI failed after the call connected; carrying on", call.id, exc_info=True)
            answered = True
        finally:
            if self.events:
                self.events.done(call.channel_id)
        if answered:
            await self._note_forwarding(call, dialled)
            await call.conversation_over.wait()
        else:
            await self._note_forwarding(call, dialled, up=False)
            # The owner hanging up while it rings also makes the channel vanish.
            call.status = "cancelled" if call.cancel_requested else "not_answered"
            call.set_outcome("not_answered")
            if not call.cancel_requested:
                call.last_cause = dialled.cause[0] if dialled is not None and dialled.seen and dialled.cause else None
                note = how_it_ended(time.monotonic() - dialled_at, self.cfg.ring_timeout_seconds, dialled)
                log.info("call %s: %s", call.id, note)
                call.notes.append(note)
            await self.ari.hangup(call.channel_id)

    async def _note_forwarding(self, call: CallState, dialled: Dialled | None, up: bool = True) -> None:
        """Record whether the call was forwarded on its way, and what is known
        of where. Two sources: forwards the PBX followed itself (in its events,
        counted and with their targets), and, while the call is up, what the
        far network signalled on the trunk leg. A network that forwards without
        saying so leaves nothing, so "hops" is a minimum. Never in the way of
        the call: it runs beside the conversation and gives up after 5 seconds."""
        if dialled is None:
            return
        try:
            found: dict[str, Any] = {}
            if dialled.forwards:
                found["pbx"] = list(dialled.forwards)
            if up:
                network = await asyncio.wait_for(self.ari.redirected(dialled.channels[:0:-1]), 5) or {}
                answered_as = network.pop("answered_as", "")
                # Only when it is neither the number we dialled nor our own, whatever the prefix.
                ours = {dial_digits(n)[-8:] for n in (call.phone, self.cfg.caller_id, self.cfg.callback_number) if n}
                if dial_digits(answered_as)[-8:] not in ours | {""}:
                    found["answered_as"] = answered_as
                if network:
                    found["network"] = network
            if not found:
                return
            # A forward the PBX followed also sets the count on the new leg.
            found["hops"] = max(len(found.get("pbx", [])), found.get("network", {}).get("count", 0))
            call.schedule["forwarded"] = found
            call.changed()
            log.info("call %s: %s", call.id, forwarded_text(found))
        except Exception as exc:
            log.info("call %s: couldn't read whether it was forwarded: %r", call.id, exc)

    def _email(self, call: CallState) -> None:
        """After a call that connected, in the background: level its recording,
        then email the report (EMAIL_TO) with the levelled file."""
        task = asyncio.create_task(self._after_call(call.to_row(), call.brief.direction))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _after_call(self, row: dict, direction: str) -> None:
        if direction == "inbound" and row.get("campaign"):
            try:
                self.handle_callback(row)
            except Exception:
                log.warning("call %s: looking for the call it returns failed", row["id"], exc_info=True)
        if self.cfg.recordings_dir and row.get("recording"):
            await level_recording(self.cfg, row["id"], row["recording"])
        if wants_email(self.cfg, direction):
            await email_call(self.cfg, row, f"{self.cfg.public_url}/calls/{row['id']}")

    def _too_late(self, call: CallState) -> bool:
        """Outside calling hours: the call fails instead of dialling."""
        s = call.schedule
        late = self.hours_error(call.phone, s.get("zone") or self.cfg.timezone, bool(s.get("ignore_hours")))
        if late:
            call.status = "failed"
            call.error = f"Not dialled: {late}"
        return bool(late)

    async def _wait_connected(self, call: CallState) -> bool:
        """Wait for AudioSocket to connect, or for the channel to vanish (busy / no answer)."""
        deadline = time.monotonic() + self.cfg.ring_timeout_seconds + 15
        while time.monotonic() < deadline:
            try:
                await asyncio.wait_for(call.connected.wait(), 3)
                return True
            except TimeoutError:
                if not await self.ari.channel_exists(call.channel_id):
                    return call.connected.is_set()
        return call.connected.is_set()  # it may have connected during that last look

    def handover_target(self, asked: str) -> tuple[str, str, str] | None:
        """One of the server's HANDOVER phones as (id, name, number), found by
        its id ("handover_01") or by its name, whatever the capitals."""
        asked = " ".join((asked or "").lower().split())
        for id_, phone in (self.cfg.handover_to or {}).items():
            if asked and asked in (id_, phone.name.lower()):
                return id_, phone.name, phone.number
        return None

    def handover_person(self, transfer_to: str) -> str:
        """Who answers that phone when it isn't the owner: they are named on
        the call in the owner's place. "" for the owner, or no such phone."""
        target = self.handover_target(transfer_to)
        person = self.cfg.handover_to[target[0]].person if target else ""
        return "" if person.lower() == self.cfg.owner_name.lower() else person

    def no_such_phone(self, asked: str) -> str:
        known = "; ".join(f"{id_} ({phone.name})" for id_, phone in (self.cfg.handover_to or {}).items())
        return (f"transfer_to {asked!r} isn't one of this server's HANDOVER phones"
                + (f": {known}" if known else ": none are set, so no call can bring the owner in"))

    def set_transfer_to(self, call_id: str, asked: str) -> str | None:
        """Change which phone a call may ring the owner on, or with "" take
        that away, while it hasn't been dialled. None if done, else why not."""
        call = self.calls.get(call_id)
        if call is None or call.status in FINAL_STATUSES:
            return "no such call waiting: it has ended or never existed"
        if call.brief.direction == "inbound":
            return "an incoming call never brings the owner in"
        if call.status not in PENDING_STATUSES | {"queued"} or call.channel_id:
            return "it is being dialled or is on the line: too late to change"
        target = self.handover_target(asked)
        if (asked or "").strip() and target is None:
            return self.no_such_phone(asked)
        call.brief.transfer_to = target[0] if target else ""
        call.changed()
        return None

    def handover_number(self, brief: Brief) -> str | None:
        """The owner's number this call may ring, from the HANDOVER settings. None: it may not."""
        if not brief.transfer_to or brief.direction == "inbound":
            return None
        target = self.handover_target(brief.transfer_to)
        return target[2] if target else None

    async def ring_owner(self, call: CallState):
        """Ring the owner on a second line for this call. Their line as
        (reader, writer, channel id) once they answer, or None. The number
        comes from the server's settings, never from the call."""
        number = self.handover_number(call.brief)
        if number is None:
            return None
        leg_id, channel_id = str(uuid.uuid4()), str(uuid.uuid4())
        answered = self.owner_lines[leg_id] = asyncio.get_running_loop().create_future()
        seconds = self.cfg.handover_answer_seconds
        try:
            await self.ari.originate(
                self.cfg.dial_endpoint.format(number=dial_string(number, self.cfg.dial_rules)), leg_id,
                self.cfg.caller_id, self.cfg.audiosocket_advertise, seconds, channel_id=channel_id,
                context="phone-agent-owner")
            reader, writer = await asyncio.wait_for(answered, seconds + 5)
            return reader, writer, channel_id
        except Exception as exc:
            log.info("call %s: the owner's line didn't come up: %s", call.id,
                     "no answer" if isinstance(exc, TimeoutError) else repr(exc))
            try:
                await self.ari.hangup(channel_id)
            except Exception:
                pass
            return None
        finally:
            self.owner_lines.pop(leg_id, None)

    async def handle_audiosocket(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            call_id = await asyncio.wait_for(ass.read_call_uuid(reader), AUDIOSOCKET_HELLO_SECONDS)
        except TimeoutError:
            log.warning("AudioSocket connection sent no call id in %d s", AUDIOSOCKET_HELLO_SECONDS)
            writer.close()
            return
        except (ValueError, asyncio.IncompleteReadError) as exc:
            log.warning("bad AudioSocket connection: %s", exc)
            writer.close()
            return
        waiting = self.owner_lines.pop(call_id, None)
        if waiting is not None and not waiting.done():
            waiting.set_result((reader, writer))  # the owner answered: the call's handover takes the line
            return
        call = self.calls.get(call_id)
        if (call is None or call.connected.is_set() or call.status not in CONNECTABLE_STATUSES
                or call.cancel_requested):
            # Unknown, already on the line, or late: the call gave up waiting
            # (not answered, the PBX was too slow, the owner cancelled it).
            log.warning("AudioSocket for %s call %s", call.status if call else "unknown", call_id)
            writer.write(ass.encode(ass.KIND_HANGUP))
            writer.close()
            return

        call.status = "connected"
        call.started = time.time()
        call.recording = f"phone-agent/{call.id}.wav"
        call.connected.set()

        inbound = call.brief.direction == "inbound"
        send_dtmf = None
        if self.ami is not None and not inbound:
            async def send_dtmf(digits: str) -> None:
                # Real keypad events, sent on as RFC 2833 by the trunk.
                await self.ami.play_dtmf(await self.ari.channel_name(call.channel_id), digits)

        session = CallSession(
            call,
            reader,
            writer,
            self.speech,
            self.inbound_dialog if inbound else self.dialog,
            max_call_seconds=(self.cfg.inbound_max_seconds if inbound
                              else call.schedule.get("max_seconds") or self.cfg.max_call_seconds),
            hold_timeout_seconds=self.cfg.hold_timeout_seconds,
            # A call given a longer limit may also wait that long in a queue.
            max_hold_seconds=max(self.cfg.max_hold_seconds, call.schedule.get("max_seconds") or 0),
            barge_in=self.cfg.barge_in,
            send_dtmf=send_dtmf,
            bring_owner=(lambda: self.ring_owner(call)) if self.handover_number(call.brief) else None,
            joins=self.handover_person(call.brief.transfer_to) if self.handover_number(call.brief) else "",
            hang_up_leg=self.ari.hangup if self.ari else None,
            agent_names=tuple(n for n in (self.cfg.agent_name, *self.cfg.agent_name_variants) if n) or ("assistant",),
        )
        try:
            call.changed()
            await session.run()
        finally:
            call.status = "failed" if call.error and not call.transcript else "finished"
            call.conversation_over.set()
            if inbound:  # outbound calls are wrapped up by _run
                call.ended = time.time()
                call.changed()
                call.done.set()
                self._email(call)
                self._forget(call)
