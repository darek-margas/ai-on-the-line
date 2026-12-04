# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Darek Margas. See NOTICE.
"""Why a call didn't connect, from the PBX's event stream."""

import asyncio
import json

import websockets

from phone_agent.ari import AriEvents, Dialled
from phone_agent.calls import how_it_ended

ID = "89b1f2c3-5fcf-49dd-863f-af44e1201e57"


def ch(channel_id, name, state="Down"):
    return {"id": channel_id, "name": name, "state": state}


OURS = ch(ID, "Local/7998@from-internal-0000002c;1")
OTHER = ch(ID + ";2", "Local/7998@from-internal-0000002c;2", "Ring")
TRUNK = ch("1796377999.300", "PJSIP/trunk-00000041")

# Captured on 4 December from a call to an extension that doesn't exist:
# FreePBX plays its announcement as early audio, then signals congestion.
NO_SUCH_EXTENSION = [
    {"type": "ChannelCreated", "channel": OURS},
    {"type": "ChannelCreated", "channel": OTHER},
    {"type": "Dial", "peer": OURS, "dialstatus": "", "dialstring": "7998@from-internal/n"},
    {"type": "Dial", "peer": OURS, "dialstatus": "PROGRESS", "dialstring": "7998@from-internal/n"},
    {"type": "ChannelStateChange", "channel": {**OTHER, "state": "Busy"}},
    {"type": "Dial", "peer": OURS, "dialstatus": "CONGESTION", "dialstring": "7998@from-internal/n"},
    {"type": "ChannelHangupRequest", "channel": OTHER, "cause": 16},
    {"type": "ChannelDestroyed", "channel": OURS, "cause": 0, "cause_txt": "Unknown"},
    {"type": "ChannelDestroyed", "channel": OTHER, "cause": 34, "cause_txt": "Circuit/channel congestion"},
]


def fed(events, channel_id=ID):
    dialled = Dialled(channel_id)
    for event in events:
        dialled.feed(event)
    return dialled


def test_the_cause_comes_from_the_other_half_of_the_local_channel():
    dialled = fed(NO_SUCH_EXTENSION)
    assert dialled.status == "CONGESTION"
    assert dialled.cause == (34, "Circuit/channel congestion")
    assert dialled.early_audio and not dialled.rang
    note = how_it_ended(8, 45, dialled)
    assert note.startswith("Not connected: the network could not carry the call (congestion), 8 seconds after dialling.")
    assert "Audio came back before that" in note
    assert note.endswith("The PBX reported dial status CONGESTION, hang-up cause 34 (Circuit/channel congestion).")


def test_a_trunk_leg_the_pbx_dialled_decides():
    """The mobile on 4 December: the network took the call, played 22 seconds
    of early audio and dropped it. The PBX's log had CHANUNAVAIL and cause 127;
    this is the same thing as events, with the trunk channel as a third leg."""
    dialled = fed([
        {"type": "Dial", "peer": OURS, "dialstatus": ""},
        {"type": "Dial", "caller": OTHER, "peer": TRUNK, "dialstatus": ""},
        {"type": "Dial", "caller": OTHER, "peer": TRUNK, "dialstatus": "PROGRESS"},
        {"type": "Dial", "caller": OTHER, "peer": TRUNK, "dialstatus": "CHANUNAVAIL"},
        {"type": "ChannelDestroyed", "channel": TRUNK, "cause": 127, "cause_txt": "Interworking, unspecified"},
        {"type": "Dial", "peer": OURS, "dialstatus": "CONGESTION"},
        {"type": "ChannelDestroyed", "channel": OURS, "cause": 0, "cause_txt": "Unknown"},
        {"type": "ChannelDestroyed", "channel": OTHER, "cause": 34, "cause_txt": "Circuit/channel congestion"},
    ])
    assert dialled.status == "CHANUNAVAIL"
    assert dialled.cause == (127, "Interworking, unspecified")
    note = how_it_ended(22, 45, dialled)
    assert "their network ended the call without giving a reason, 22 seconds after dialling" in note
    assert "dial status CHANUNAVAIL, hang-up cause 127 (Interworking, unspecified)" in note


def test_busy_and_a_phone_that_rang():
    busy = fed([
        {"type": "Dial", "caller": OTHER, "peer": TRUNK, "dialstatus": "BUSY"},
        {"type": "ChannelDestroyed", "channel": TRUNK, "cause": 17, "cause_txt": "User busy"},
    ])
    assert how_it_ended(3, 45, busy).startswith("Not connected: the line was busy, 3 seconds after dialling.")
    rejected = fed([
        {"type": "Dial", "caller": OTHER, "peer": TRUNK, "dialstatus": "RINGING"},
        {"type": "ChannelDestroyed", "channel": TRUNK, "cause": 21, "cause_txt": "Call Rejected"},
    ])
    note = how_it_ended(12, 45, rejected)
    assert "the call was rejected" in note and "Their phone was ringing before that." in note


def test_ringing_out_keeps_the_plain_sentence():
    dialled = fed([
        {"type": "Dial", "caller": OTHER, "peer": TRUNK, "dialstatus": "RINGING"},
        {"type": "Dial", "caller": OTHER, "peer": TRUNK, "dialstatus": "NOANSWER"},
        {"type": "ChannelDestroyed", "channel": TRUNK, "cause": 19, "cause_txt": "No answer from user"},
    ])
    note = how_it_ended(46, 45, dialled)
    assert note.startswith("Rang for 45 seconds with no answer.")
    assert "dial status NOANSWER" in note


def test_other_calls_and_our_own_audio_leg_are_ignored():
    stranger = ch("1796300000.1", "PJSIP/101-00000007")
    dialled = fed([
        {"type": "Dial", "caller": ch("x", "PJSIP/102-00000008"), "peer": stranger, "dialstatus": "BUSY"},
        {"type": "ChannelDestroyed", "channel": stranger, "cause": 17, "cause_txt": "User busy"},
        {"type": "Dial", "caller": OURS, "peer": ch("1.2", "AudioSocket/192.0.2.1:9092-abc"), "dialstatus": "ANSWER"},
    ])
    assert not dialled.seen and dialled.status == "" and dialled.cause is None
    # No events for this call: the note falls back to timing.
    assert how_it_ended(9, 45, dialled) == how_it_ended(9, 45)


async def test_the_stream_feeds_watched_calls_and_reconnects():
    seen_headers = []
    connections = 0

    async def pbx(ws):
        nonlocal connections
        connections += 1
        seen_headers.append((ws.request.path, ws.request.headers.get("Authorization")))
        if connections == 1:
            await ws.close()  # the PBX restarting
            return
        for event in NO_SUCH_EXTENSION:
            await ws.send(json.dumps(event))
        await ws.send("not json")
        await asyncio.sleep(5)

    async with websockets.serve(pbx, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        events = AriEvents(f"http://127.0.0.1:{port}/ari", "agent", "secret")
        assert "secret" not in events.url and events.url.startswith(f"ws://127.0.0.1:{port}/ari/events?app=phone-agent-")
        dialled = events.watch(ID)
        task = asyncio.create_task(events.run())
        try:
            for _ in range(100):
                if dialled.cause:
                    break
                await asyncio.sleep(0.05)
        finally:
            task.cancel()
        assert connections == 2
        assert dialled.cause == (34, "Circuit/channel congestion")
        assert seen_headers[0][1].startswith("Basic ") and "subscribeAll=true" in seen_headers[0][0]
        events.done(ID)
        assert not events._watched
