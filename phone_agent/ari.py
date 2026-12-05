# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Darek Margas. See NOTICE.
"""Minimal Asterisk REST Interface client: originate, keypad tones, hang up,
and the event stream, which says why a call that never connected ended."""

import asyncio
import base64
import json
import logging
import secrets

import httpx
import websockets

log = logging.getLogger(__name__)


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

    def feed(self, event: dict) -> None:
        kind = event.get("type")
        if kind == "Dial":
            peer = event.get("peer") or {}
            peer_id = peer.get("id")
            if not peer_id or str(peer.get("name", "")).startswith("AudioSocket/"):
                return  # the answered call being connected to us
            if peer_id not in self.channels:
                if (event.get("caller") or {}).get("id") not in self.channels:
                    return
                self.channels.append(peer_id)  # a leg the PBX dialled for this call
            self.seen = True
            status = event.get("dialstatus") or ""
            if status == "RINGING":
                self.rang = True
            elif status == "PROGRESS":
                self.early_audio = True
            elif status:
                self.statuses[peer_id] = status
            return
        channel = event.get("channel") or {}
        if channel.get("id") not in self.channels:
            return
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
