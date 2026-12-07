# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Darek Margas. See NOTICE.
"""Minimal Asterisk REST Interface client: originate, keypad tones, hang up,
and the event stream, which says why a call that never connected ended."""

import asyncio
import base64
import json
import logging
import re
import secrets

import httpx
import websockets

log = logging.getLogger(__name__)


def forwarded_text(found: dict) -> str:
    """One sentence for the call's page from what _note_forwarding recorded."""
    hops, pbx, network = found.get("hops") or 0, found.get("pbx") or [], found.get("network") or {}
    parts = []
    if hops:
        parts.append(f"Forwarded at least {'once' if hops == 1 else f'{hops} times'}.")
    if pbx:
        parts.append(f"The PBX was sent on to {', then '.join(pbx)}.")
    if network.get("count"):
        detail = "".join(f" {word} {network[key]}" for key, word in (("from", "from"), ("to", "to")) if network.get(key))
        reason = f" ({network['reason']})" if network.get("reason") else ""
        parts.append(f"Their network reported a forward{detail}{reason}.")
    if found.get("answered_as"):
        parts.append(f"The line that answered gave its number as {found['answered_as']}.")
    return " ".join(parts)


class Ari:
    def __init__(self, url: str, user: str, password: str):
        self.http = httpx.AsyncClient(base_url=url, auth=(user, password), timeout=10)

    async def originate(self, endpoint: str, call_id: str, caller_id: str, audiosocket: str, timeout: int,
                        channel_id: str | None = None, context: str = "phone-agent") -> str:
        """Dial out; when answered, the channel runs [phone-agent] which connects AudioSocket.
        channel_id: the id the channel gets, chosen by us so a lost reply can't
        leave a call ringing that we have no name for."""
        params = {
            "endpoint": endpoint,
            "context": context,
            "extension": "s",
            "priority": 1,
            "timeout": timeout,
        }
        if caller_id:
            params["callerId"] = caller_id
        if channel_id:
            params["channelId"] = channel_id
        response = await self.http.post(
            "/channels",
            params=params,
            json={"variables": {"AGENT_UUID": call_id, "AGENT_SOCKET": audiosocket}},
        )
        response.raise_for_status()
        return response.json()["id"]

    async def channel_exists(self, channel_id: str) -> bool:
        response = await self.http.get(f"/channels/{channel_id}")
        if response.status_code == 404:
            return False
        response.raise_for_status()
        return True

    async def channel_name(self, channel_id: str) -> str:
        response = await self.http.get(f"/channels/{channel_id}")
        response.raise_for_status()
        return response.json()["name"]

    async def variable(self, channel_id: str, name: str) -> str:
        """A channel variable or dialplan function such as REDIRECTING(count).
        Empty when the channel is gone or the PBX can't read it."""
        response = await self.http.get(f"/channels/{channel_id}/variable", params={"variable": name})
        if response.status_code != 200:
            return ""
        return str(response.json().get("value") or "")

    async def redirected(self, channel_ids: list[str]) -> dict | None:
        """What the far side's signalling said about forwarding, read from the
        legs of a call that is up (outermost first).

        A "181 Call Is Being Forwarded" or a followed 302 leaves a count on
        the leg: with PJSIP it is 1 however many times the call moved on, so
        it says "forwarded", not how far. "to" is there when the carrier named
        the target (a Diversion or History-Info header). "answered_as" is the
        far party's number as the trunk leg has it: CALLERID(num) there, which
        PJSIP replaces with the identity the carrier asserts in its replies
        (P-Asserted-Identity) when the trunk trusts it. Until then it is the
        number dialled, so the caller compares the two. Not CONNECTEDLINE: on
        that leg it is our own number, which is what six calls on 7 December
        were filed with."""
        clean = lambda value: re.sub(r"[^0-9A-Za-z+_]", "", value)[:32]  # it comes from their network
        found: dict = {}
        for channel_id in channel_ids:
            count = await self.variable(channel_id, "REDIRECTING(count)")
            if "count" not in found and count.isdigit() and int(count) > 0:
                found["count"] = int(count)
                for key, name in (("from", "from-num"), ("to", "to-num"), ("reason", "reason")):
                    value = clean(await self.variable(channel_id, f"REDIRECTING({name})"))
                    if value and value != "unknown":
                        found[key] = value
            if "answered_as" not in found and not channel_id.endswith(";2"):
                number = clean(await self.variable(channel_id, "CALLERID(num)"))
                if number:
                    found["answered_as"] = number
        return found or None

    async def hangup(self, channel_id: str) -> None:
        response = await self.http.delete(f"/channels/{channel_id}")
        if response.status_code not in (204, 404):
            response.raise_for_status()

    async def info(self) -> dict:
        response = await self.http.get("/asterisk/info")
        response.raise_for_status()
        return response.json()


class Dialled:
    """What the PBX's events said about one outgoing call before it connected.

    With the default endpoint (Local/number@from-internal) a call is several
    channels: the two halves of the Local channel, then whatever the PBX's
    own Dial starts, usually a trunk channel. The reason a call failed is on
    the outermost one; our own half only says "Unknown"."""

    def __init__(self, channel_id: str):
        # Asterisk names the other half of a Local channel "<id>;2".
        self.channels = [channel_id, channel_id + ";2"]
        self.statuses: dict[str, str] = {}
        self.causes: dict[str, tuple[int, str]] = {}
        self.rang = False
        self.early_audio = False
        self.seen = False  # any event at all: the stream was up for this call
        self.forwards: list[str] = []  # where the PBX was told to send the call instead, in order
        # The far halves of Local channels the PBX made for this call. Only the
        # one we originate is named "<id>;2"; these are known by name.
        self._names: set[str] = set()

    def _adopt(self, channel: dict) -> None:
        channel_id, name = channel.get("id"), str(channel.get("name") or "")
        if channel_id and channel_id not in self.channels:
            self.channels.append(channel_id)
        if name.startswith("Local/") and name.endswith(";1"):
            self._names.add(name[:-1] + "2")

    def _ours(self, channel: dict) -> bool:
        return channel.get("id") in self.channels or (channel.get("name") or "") in self._names

    def feed(self, event: dict) -> None:
        kind = event.get("type")
        if kind == "Dial":
            peer = event.get("peer") or {}
            peer_id = peer.get("id")
            if not peer_id or str(peer.get("name", "")).startswith("AudioSocket/"):
                return  # the answered call being connected to us
            caller = event.get("caller") or {}
            if peer_id not in self.channels:
                if not self._ours(caller):
                    return
                self._adopt(caller)  # before its peer: the outermost leg stays last
                self._adopt(peer)  # a leg the PBX dialled for this call
            self.seen = True
            if event.get("forward"):
                # The leg answered "try this number instead" (a 302, or a phone's
                # own forward) and the PBX is following it. The event's CANCEL is
                # the old leg being dropped, not how the call ended.
                target = re.sub(r"[^0-9A-Za-z+*#]", "", str(event["forward"]).split("@")[0])[:32]
                self.forwards.append(target or "?")
                self._adopt(event.get("forwarded") or {})
                return
            status = event.get("dialstatus") or ""
            if status == "RINGING":
                self.rang = True
            elif status == "PROGRESS":
                self.early_audio = True
            elif status:
                self.statuses[peer_id] = status
            return
        channel = event.get("channel") or {}
        if not self._ours(channel):
            return
        self._adopt(channel)
        self.seen = True
        if kind == "ChannelStateChange" and channel.get("state") == "Ringing":
            self.rang = True
        elif kind == "ChannelDestroyed":
            try:
                cause = int(event.get("cause") or 0)
            except (TypeError, ValueError):
                cause = 0
            self.causes[channel["id"]] = (cause, str(event.get("cause_txt") or ""))

    @property
    def status(self) -> str:
        """The dial status of the outermost leg that has one."""
        for channel_id in reversed(self.channels):
            if channel_id in self.statuses:
                return self.statuses[channel_id]
        return ""

    @property
    def cause(self) -> tuple[int, str] | None:
        """The hang-up cause of the outermost leg that gave a real one.
        0 is "unknown" and 16 is a normal hang-up: neither explains a failure."""
        for channel_id in reversed(self.channels):
            found = self.causes.get(channel_id)
            if found and found[0] not in (0, 16):
                return found
        return None


class AriEvents:
    """The ARI event stream, kept open in the background.

    Calls go through the dialplan, not a Stasis application, so nothing is
    sent to us unless we ask for every channel's events (subscribeAll). The
    application name is random: Asterisk gives a name to one connection only,
    and a second agent on the same PBX would otherwise take this one's place.

    Nothing depends on it. While it is down, a call that doesn't connect gets
    the note based on timing instead."""

    def __init__(self, url: str, user: str, password: str):
        scheme, _, rest = url.partition("://")
        app = "phone-agent-" + secrets.token_hex(4)
        self.url = f"{'wss' if scheme == 'https' else 'ws'}://{rest}/events?app={app}&subscribeAll=true"
        self._headers = {"Authorization": "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()}
        self._watched: dict[str, Dialled] = {}
        self.connected = False

    def watch(self, channel_id: str) -> Dialled:
        dialled = self._watched[channel_id] = Dialled(channel_id)
        return dialled

    def done(self, channel_id: str) -> None:
        self._watched.pop(channel_id, None)

    def feed(self, event: dict) -> None:
        for dialled in self._watched.values():
            dialled.feed(event)

    async def run(self) -> None:
        delay = 1
        while True:
            try:
                async with websockets.connect(self.url, additional_headers=self._headers, max_size=2**20) as ws:
                    log.info("PBX event stream connected")
                    self.connected = True
                    delay = 1
                    async for message in ws:
                        if not self._watched:
                            continue  # no call being dialled: nothing to learn
                        try:
                            event = json.loads(message)
                        except ValueError:
                            continue
                        if isinstance(event, dict):
                            self.feed(event)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # The exception text, never the request: its headers hold the password.
                if self.connected or delay == 1:
                    log.warning("PBX event stream down (%s: %s); trying again", type(exc).__name__, str(exc)[:200])
            self.connected = False
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60)
