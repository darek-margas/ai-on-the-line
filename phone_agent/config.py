# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Darek Margas. See NOTICE.
"""Settings, read once from environment variables (see .env.example)."""

import os
import re
from typing import NamedTuple
from dataclasses import dataclass, field

from .dialing import TYPES, DialRules


def _call_hours(value: str) -> tuple[str, str]:
    """"8:30-18:30" -> ("08:30", "18:30"): the hours are compared as text."""
    match = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*", value)
    if not match:
        raise ValueError(f"CALL_HOURS must look like 08:30-18:30, not {value!r}")
    h1, m1, h2, m2 = map(int, match.groups())
    if h1 > 23 or h2 > 24 or m1 > 59 or m2 > 59 or (h2 == 24 and m2):
        raise ValueError(f"CALL_HOURS has a time that doesn't exist: {value!r}")
    return f"{h1:02d}:{m1:02d}", f"{h2:02d}:{m2:02d}"


def _env(name: str, default: str | None = None) -> str:
    value = os.environ.get(name, default)
    if value is None:
        raise RuntimeError(f"Missing required environment variable {name}")
    return value


def _audio_rate(value: str) -> int:
    """The rates both AudioSocket and the speech detector take. Another one used
    to start fine and end every call at its first frame, filed as a hang-up."""
    if value.strip() not in ("8000", "16000", "32000", "48000"):
        raise RuntimeError(f"AUDIO_RATE must be 8000, 16000, 32000 or 48000, not {value!r}")
    return int(value)


def _bool(name: str, default: bool) -> bool:
    """A yes/no setting. Anything that isn't clearly one or the other stops the
    start: "yes" read as off once meant callers weren't told they were recorded."""
    value = os.environ.get(name, "").strip().lower()
    if not value:
        return default
    if value in ("true", "yes", "on", "1"):
        return True
    if value in ("false", "no", "off", "0"):
        return False
    raise RuntimeError(f"{name} must be true or false, not {os.environ[name]!r}")


def _host_port(value: str, default_port: int) -> tuple[str, int]:
    host, _, port = value.partition(":")
    return host, int(port or default_port)


@dataclass(frozen=True)
class Config:
    data_dir: str
    http_host: str
    http_port: int

    # AudioSocket server; ADVERTISE is how Asterisk reaches us (host:port).
    audiosocket_bind: tuple[str, int]
    audiosocket_advertise: str
    # Call audio rate; must match c(slinNN) in the dialplan's Dial(AudioSocket/...).
    audio_rate: int

    # Asterisk REST Interface on the FreePBX box.
    ari_url: str
    ari_user: str
    ari_password: str
    # {number} is replaced. Local/.../n goes through FreePBX outbound routes.
    dial_endpoint: str
    caller_id: str
    # Optional AMI over HTTP (http://pbx:8088/rawman), for real DTMF key presses.
    ami_url: str
    ami_user: str
    ami_password: str
    ring_timeout_seconds: int

    # Wyoming services (the same containers Home Assistant uses).
    stt: tuple[str, int]
    stt_language: str
    tts: tuple[str, int]
    tts_voice: str
    # How the voice should say awkward words: "Siobhan=Shivawn,Nguyen=Win".
    tts_pronounce: dict[str, str]

    # In-call LLM: "claude:<model>" or "ollama:<model>".
    dialog_llm: str
    ollama_url: str
    # Every request resets how long Ollama keeps the model loaded; match what
    # Home Assistant uses so we never shorten it. -1 = keep loaded forever.
    ollama_keep_alive: str

    owner_name: str
    timezone: str
    call_hours: tuple[str, str]
    max_concurrent_calls: int
    max_call_seconds: int
    hold_timeout_seconds: int
    barge_in: bool

    recordings_dir: str
    # Shared secret for the HTTP port (MCP, status pages, recordings). Empty = no auth.
    api_token: str = ""
    # Incoming calls the PBX hands over (POST /inbound): how many at once, and how long each may run.
    max_inbound_calls: int = 1
    inbound_max_seconds: int = 900
    # How the agent refers to the owner (he, she or they), and what the call
    # screener may say about them. Empty bio = no small talk about the owner.
    owner_pronouns: str = "they"
    owner_bio: str = ""
    # The agent's own name, given when someone asks for it. Empty: "I'm <owner>'s assistant".
    agent_name: str = "Jenny"
    # Bringing the owner into a call (handover.py). handover_to: id -> HandoverPhone
    # for each HANDOVER_nn setting; a call may only name one of these.
    agent_name_variants: tuple = ()  # how speech recognition spells the name
    handover_to: dict = None
    handover_answer_seconds: int = 30
    # Downloaded recordings: a spoken "Recorded with AI on the Line." at the end,
    # and the voice named in the credit line (empty if you use another voice).
    export_spoken_credit: bool = True
    credit_voice: str = "Jenny (Dioco)"
    # The call screener tells callers the call is recorded (in its greeting).
    # Transcribe half a second of silence this often, so a Whisper shared with
    # other things hasn't gone cold when someone rings. 0 = off.
    stt_keep_warm_seconds: int = 0
    screener_recording_notice: bool = True
    # Outgoing calls: when their recorded announcement says the call is recorded,
    # say ours is too (per call: place_call's recording_notice).
    recording_notice: bool = False
    # Which numbers may be dialled (DIAL_* settings; see docs/dialling.md).
    dial_rules: DialRules = field(default_factory=DialRules)
    # Where calls that hide our caller ID are sent instead of dial_endpoint: a
    # PBX context that marks the call private and then dials as usual.
    dial_hidden_endpoint: str = ""
    # Who approves outgoing calls (see SECURITY.md). "off": they dial at once.
    # "new_numbers": extensions, APPROVED_NUMBERS and numbers approved before dial
    # at once; anything else waits for the owner on the call page. "all": every
    # call waits. Approving needs APPROVAL_TOKEN, which Claude must not have.
    call_approval: str = "off"
    approval_token: str = ""
    approved_numbers: list[str] = field(default_factory=list)
    approval_hours: float = 24.0  # an unapproved call is dropped this long after it was due
    # Longest time on hold (queue music and messages) before giving up. Hold time
    # doesn't count against max_call_seconds.
    max_hold_seconds: int = 1800
    # In-call LLM for incoming calls, same format as dialog_llm. Empty = use dialog_llm.
    inbound_dialog_llm: str = ""
    # Email a report when a call ends (notify.py). Off unless email_to and smtp_host are set.
    smtp_host: str = ""
    smtp_port: int = 25
    email_to: str = ""
    email_from: str = ""
    email_calls: str = "inbound"  # "inbound" or "all"
    email_max_mb: float = 15.0  # bigger recordings are linked, not attached
    # Campaigns and the callbacks that come in while one is open (campaigns.py). None of these is a
    # secret: a threshold can be measured from outside. The limits are what stop guessing.
    callbacks: bool = True  # match callbacks to calls and propose return calls
    campaign_max_days: int = 14
    callback_threshold: float = 0.72
    callback_margin: float = 0.12
    callback_aliases: dict = None  # as Whisper hears a name -> as it is written
    callback_never: tuple = None  # organisations that never get a return call; None: the built-in list, (): none
    callback_number: str = ""  # our number as a callee sees it, for "ring me back on ..."; empty: "this number"
    callback_never_types: tuple = ("shared_cost", "toll_free", "premium")
    callback_returns_per_call: int = 1
    callback_returns_per_day: int = 5
    callback_returns_per_caller: int = 1
    # The program that levels a call's recording (level.py); "off" to leave it to the PBX.
    leveller: str = "aotl-level"
    # Our own levelled copies (kept when the recordings mount is read-only): days to keep, 0 = for good.
    levelled_keep_days: int = 0
    public_url: str = ""

    @classmethod
    def from_env(cls) -> "Config":
        start, end = _call_hours(_env("CALL_HOURS", "08:30-18:30"))
        return cls(
            data_dir=_env("DATA_DIR", "./data"),
            http_host=_env("HTTP_HOST", "0.0.0.0"),
            http_port=int(_env("HTTP_PORT", "8090")),
            audiosocket_bind=_host_port(_env("AUDIOSOCKET_BIND", "0.0.0.0:9092"), 9092),
            audiosocket_advertise=_env("AUDIOSOCKET_ADVERTISE"),
            audio_rate=_audio_rate(_env("AUDIO_RATE", "16000")),
            ari_url=_env("ARI_URL").rstrip("/"),
            ari_user=_env("ARI_USER"),
            ari_password=_env("ARI_PASSWORD"),
            dial_endpoint=_env("DIAL_ENDPOINT", "Local/{number}@from-internal/n"),
            caller_id=_env("CALLER_ID", ""),
            ami_url=_env("AMI_URL", ""),
            ami_user=_env("AMI_USER", ""),
            ami_password=_env("AMI_PASSWORD", ""),
            ring_timeout_seconds=int(_env("RING_TIMEOUT_SECONDS", "45")),
            stt=_host_port(_env("WYOMING_STT", "localhost:10300"), 10300),
            stt_language=_env("STT_LANGUAGE", "en"),
            stt_keep_warm_seconds=_keep_warm(_env("STT_KEEP_WARM_SECONDS", "0")),
            tts=_host_port(_env("WYOMING_TTS", "localhost:10200"), 10200),
            tts_voice=_env("TTS_VOICE", ""),
            tts_pronounce=dict(
                pair.split("=", 1) for pair in _env("TTS_PRONOUNCE", "").split(",") if "=" in pair
            ),
            dialog_llm=_env("DIALOG_LLM", "claude:claude-haiku-5-5"),
            ollama_url=_env("OLLAMA_URL", "http://localhost:11434").rstrip("/"),
            ollama_keep_alive=_env("OLLAMA_KEEP_ALIVE", "-1"),
            owner_name=_env("OWNER_NAME"),
            timezone=_env("TIMEZONE", "UTC"),
            call_hours=(start, end),
            max_concurrent_calls=int(_env("MAX_CONCURRENT_CALLS", "1")),
            max_call_seconds=int(_env("MAX_CALL_SECONDS", "480")),
            hold_timeout_seconds=int(_env("HOLD_TIMEOUT_SECONDS", "240")),
            barge_in=_bool("BARGE_IN", True),
            recordings_dir=_env("RECORDINGS_DIR", ""),
            api_token=_env("API_TOKEN", "").strip(),
            max_inbound_calls=int(_env("MAX_INBOUND_CALLS", "1")),
            inbound_max_seconds=int(_env("INBOUND_MAX_SECONDS", "900")),
            owner_pronouns=_env("OWNER_PRONOUNS", "they"),
            owner_bio=_env("OWNER_BIO", ""),
            agent_name=_env("AGENT_NAME", "Jenny").strip(),
            agent_name_variants=tuple(v.strip() for v in _env("AGENT_NAME_VARIANTS", "").split(",") if v.strip()),
            handover_to=_handover_targets(os.environ),
            handover_answer_seconds=int(_env("HANDOVER_ANSWER_SECONDS", "30")),
            export_spoken_credit=_bool("EXPORT_SPOKEN_CREDIT", True),
            credit_voice=_env("CREDIT_VOICE", "Jenny (Dioco)"),
            screener_recording_notice=_bool("SCREENER_RECORDING_NOTICE", True),
            recording_notice=_bool("RECORDING_NOTICE", False),
            dial_rules=_dial_rules(),
            dial_hidden_endpoint=_hidden_endpoint(),
            inbound_dialog_llm=_env("INBOUND_DIALOG_LLM", "").strip(),
            max_hold_seconds=int(_env("MAX_HOLD_SECONDS", "1800")),
            smtp_host=_env("SMTP_HOST", "").strip(),
            smtp_port=int(_env("SMTP_PORT", "25")),
            email_to=_env("EMAIL_TO", "").strip(),
            email_from=_env("EMAIL_FROM", "").strip(),
            email_calls=_email_calls(),
            email_max_mb=float(_env("EMAIL_MAX_MB", "15")),
            leveller=_env("LEVELLER", "aotl-level").strip(),
            callbacks=_bool("CALLBACKS", True),
            campaign_max_days=int(_env("CAMPAIGN_MAX_DAYS", "14")),
            callback_threshold=float(_env("CALLBACK_THRESHOLD", "0.72")),
            callback_margin=float(_env("CALLBACK_MARGIN", "0.12")),
            callback_aliases=_pairs(_env("CALLBACK_NAME_ALIASES", "")),
            callback_never=_never(_env("CALLBACK_NEVER", "")),
            callback_number=_env("CALLBACK_NUMBER", "").strip(),
            callback_never_types=tuple(_names(_env("CALLBACK_NEVER_NUMBER_TYPES", "shared_cost,toll_free,premium")) or ()),
            callback_returns_per_call=int(_env("CALLBACK_RETURNS_PER_CALL", "1")),
            callback_returns_per_day=int(_env("CALLBACK_RETURNS_PER_DAY", "5")),
            callback_returns_per_caller=int(_env("CALLBACK_RETURNS_PER_CALLER", "1")),
            levelled_keep_days=int(_env("LEVELLED_KEEP_DAYS", "0")),
            public_url=_env("PUBLIC_URL", f"http://localhost:{_env('HTTP_PORT', '8090')}").rstrip("/"),
            **_approval(),
        )


class HandoverPhone(NamedTuple):
    name: str  # what the phone is called: "Desk phone"
    number: str
    person: str = ""  # who answers it, when that isn't the owner


def _handover_targets(environ) -> dict:
    """HANDOVER_01=Desk phone, 101 -> {"handover_01": HandoverPhone("Desk phone", "101")}.
    One setting per phone, as many as you like. The id is the setting's own
    name, so it stays the same when another line is added or removed, and a
    call scheduled for one phone can't end up ringing another. A name in the
    middle, HANDOVER_03=Sam's mobile, Sam, 0491 570 110, is the person who
    answers that phone when it isn't the owner."""
    targets = {}
    for key in sorted(environ):
        if not re.fullmatch(r"HANDOVER_\d+", key) or not environ[key].strip():
            continue
        parts = [" ".join(part.split()) for part in environ[key].split(",")]
        if len(parts) not in (2, 3) or not all(parts):
            raise RuntimeError(f"{key} must be a name and a number, like {key}=Desk phone, 101, or with the "
                               f"person who answers it in the middle: {key}=Sam's mobile, Sam, 0491 570 110")
        name, number, person = parts[0], parts[-1], parts[1] if len(parts) == 3 else ""
        if any(name.lower() == other.name.lower() for other in targets.values()):
            raise RuntimeError(f"{key}: the name {name!r} is used by another HANDOVER setting")
        targets[key.lower()] = HandoverPhone(name, number, person)
    return targets


def _names(value: str) -> tuple | None:
    """A comma-separated list; None when empty, which means "the default"."""
    names = tuple(part.strip() for part in value.split(",") if part.strip())
    return names or None


def _never(value: str) -> tuple | None:
    """CALLBACK_NEVER: a list replaces the built-in one and "none" switches it
    off. Empty keeps the built-in list: an empty variable is too easy to end
    up with by accident (a compose file that passes it through unset)."""
    return () if value.strip().lower() == "none" else _names(value)


def _pairs(value: str) -> dict:
    """"tasman holiday pastor=Tasman Holiday Parks; nicolas=Nicholas"."""
    pairs = {}
    for part in value.split(";"):
        heard, sep, written = part.partition("=")
        if sep and heard.strip() and written.strip():
            pairs[heard.strip()] = written.strip()
    return pairs


def _keep_warm(value: str) -> int:
    seconds = int(value or 0)
    if seconds < 0:
        raise SystemExit("STT_KEEP_WARM_SECONDS can't be negative; 0 turns it off")
    return max(seconds, 30) if seconds else 0  # more often than that is a load test


def _email_calls() -> str:
    which = _env("EMAIL_CALLS", "inbound").strip().lower()
    if which not in ("inbound", "all"):
        raise ValueError(f"EMAIL_CALLS must be inbound or all, not {which!r}")
    return which


APPROVAL_MODES = ("off", "new_numbers", "all")


def _approval() -> dict:
    token = _env("APPROVAL_TOKEN", "").strip()
    mode = _env("CALL_APPROVAL", "").strip().lower() or ("new_numbers" if token else "off")
    if mode not in APPROVAL_MODES:
        raise ValueError(f"CALL_APPROVAL must be one of {', '.join(APPROVAL_MODES)}, not {mode!r}")
    if mode != "off" and not token:
        raise ValueError(f"CALL_APPROVAL={mode} needs APPROVAL_TOKEN: the secret you sign in with to approve calls")
    if token and token == _env("API_TOKEN", "").strip():
        raise ValueError("APPROVAL_TOKEN must differ from API_TOKEN: Claude has API_TOKEN")
    return {
        "call_approval": mode,
        "approval_token": token,
        "approved_numbers": [n.strip() for n in _env("APPROVED_NUMBERS", "").split(",") if n.strip()],
        "approval_hours": float(_env("APPROVAL_HOURS", "24")),
    }


def _hidden_endpoint() -> str:
    endpoint = _env("DIAL_HIDE_NUMBER_ENDPOINT", "").strip()
    if endpoint and "{number}" not in endpoint:
        raise RuntimeError("DIAL_HIDE_NUMBER_ENDPOINT needs {number} in it, like DIAL_ENDPOINT")
    return endpoint


def _dial_rules() -> DialRules:
    defaults = DialRules()
    allow = {t.strip().lower() for t in _env("DIAL_ALLOW", ",".join(sorted(defaults.allow))).split(",") if t.strip()}
    unknown = allow - TYPES.keys()
    if unknown:
        raise RuntimeError(f"DIAL_ALLOW: unknown number types {sorted(unknown)}; known: {', '.join(TYPES)}")
    rules = DialRules(
        country=_env("DIAL_COUNTRY", defaults.country).strip().upper(),
        allow=allow,
        allow_international=_bool("DIAL_INTERNATIONAL", False),
        local_area_code=_env("DIAL_LOCAL_AREA_CODE", "").strip(),
        extensions=_env("DIAL_EXTENSIONS", defaults.extensions).strip(),
        allow_pattern=_env("DIAL_ALLOW_PATTERN", "").strip(),
        block_pattern=_env("DIAL_BLOCK_PATTERN", "").strip(),
        dial_format=_env("DIAL_FORMAT", defaults.dial_format).strip().lower(),
        hide_number_prefix=_env("DIAL_HIDE_NUMBER_PREFIX", "").strip(),
        hide_number_for={t.strip().lower() for t in _env(
            "DIAL_HIDE_NUMBER_FOR", ",".join(sorted(defaults.hide_number_for))).split(",") if t.strip()},
    )
    if rules.hide_number_for - TYPES.keys():
        raise RuntimeError(f"DIAL_HIDE_NUMBER_FOR: unknown number types {sorted(rules.hide_number_for - TYPES.keys())}; "
                           f"known: {', '.join(TYPES)}")
    if not re.fullmatch(r"[0-9*#]*", rules.hide_number_prefix):
        raise RuntimeError("DIAL_HIDE_NUMBER_PREFIX must be digits, * or #, e.g. 1831")
    if rules.dial_format not in ("national", "e164"):
        raise RuntimeError("DIAL_FORMAT must be national or e164")
    for name, pattern in (("DIAL_EXTENSIONS", rules.extensions), ("DIAL_ALLOW_PATTERN", rules.allow_pattern),
                          ("DIAL_BLOCK_PATTERN", rules.block_pattern)):
        try:
            re.compile(pattern)
        except re.error as e:
            raise RuntimeError(f"{name}: {e}") from None
    return rules
