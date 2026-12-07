# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Darek Margas. See NOTICE.
"""Why a call didn't connect, from the PBX's event stream."""

import asyncio
import json
import time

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


def test_a_forward_the_pbx_follows_is_counted_and_its_legs_are_followed():
    """A desk phone answers 302: the PBX drops that leg and dials the target
    through a new Local channel, whose far half dials the trunk."""
    phone = ch("1796377999.301", "PJSIP/7990-00000042")
    onward = ch("1796377999.302", "Local/0255500123@from-internal-0000002d;1")
    onward_far = ch("1796377999.303", "Local/0255500123@from-internal-0000002d;2")
    trunk = ch("1796377999.304", "PJSIP/trunk-00000043")
    dialled = fed([
        {"type": "Dial", "caller": OTHER, "peer": phone, "dialstatus": ""},
        {"type": "Dial", "caller": OTHER, "peer": phone, "forwarded": onward, "dialstatus": "CANCEL",
         "forward": "0255500123@from-internal"},
        {"type": "Dial", "caller": OTHER, "peer": onward, "dialstatus": ""},
        {"type": "Dial", "caller": onward_far, "peer": trunk, "dialstatus": ""},
        {"type": "Dial", "caller": onward_far, "peer": trunk, "dialstatus": "BUSY"},
        {"type": "ChannelDestroyed", "channel": trunk, "cause": 17, "cause_txt": "User busy"},
    ])
    assert dialled.forwards == ["0255500123"]
    assert dialled.status == "BUSY" and dialled.cause == (17, "User busy")  # not the dropped leg's CANCEL
    assert dialled.channels[-1] == trunk["id"] and onward_far["id"] in dialled.channels
    assert fed(NO_SUCH_EXTENSION).forwards == []


class Legs:
    """ARI's channel variables for the legs of a call that is up."""

    def __init__(self, values):
        self.values = values
        from phone_agent.ari import Ari
        self.redirected = lambda ids: Ari.redirected(self, ids)

    async def variable(self, channel_id, name):
        return self.values.get((channel_id, name), "")


async def forwarding(tmp_path, dialled, values, phone="0255500000", up=True, own=""):
    import dataclasses

    from tests.test_approval import BRIEF, manager_for

    manager, _ = manager_for(tmp_path)
    manager.cfg = dataclasses.replace(manager.cfg, callback_number=own)
    manager.ari = Legs(values)
    call = manager.start_call(phone, BRIEF, run_at=time.time() + 3600)
    await manager._note_forwarding(call, dialled, up=up)
    found = call.schedule.get("forwarded")
    await manager.hang_up(call.id)
    return found


async def test_what_the_network_said_is_read_from_the_trunk_leg(tmp_path):
    from phone_agent.ari import forwarded_text

    dialled = fed([{"type": "Dial", "caller": OTHER, "peer": TRUNK, "dialstatus": "ANSWER"}])
    t = TRUNK["id"]
    found = await forwarding(tmp_path, dialled, {
        (t, "REDIRECTING(count)"): "1", (t, "REDIRECTING(from-num)"): "0255500000",
        (t, "REDIRECTING(to-num)"): "0491 570 156\n", (t, "REDIRECTING(reason)"): "cfnr",
        (t, "CALLERID(num)"): "+61491570156"})
    assert found == {"hops": 1, "answered_as": "+61491570156",
                     "network": {"count": 1, "from": "0255500000", "to": "0491570156", "reason": "cfnr"}}
    text = forwarded_text(found)
    assert text.startswith("Forwarded at least once.") and "from 0255500000 to 0491570156 (cfnr)" in text
    assert "gave its number as +61491570156" in text


async def test_nothing_is_recorded_for_a_call_that_went_straight_through(tmp_path):
    dialled = fed([{"type": "Dial", "caller": OTHER, "peer": TRUNK, "dialstatus": "ANSWER"}])
    t = TRUNK["id"]
    # The connected line is the number we dialled, in the carrier's format.
    assert await forwarding(tmp_path, dialled, {(t, "REDIRECTING(count)"): "0",
                                                (t, "CALLERID(num)"): "+61255500000"}) is None
    # Our own number on that leg is us, not whoever answered.
    assert await forwarding(tmp_path, dialled, {(t, "CONNECTEDLINE(num)"): "0255509999",
                                                (t, "CALLERID(num)"): "0255509999"}, own="02 5550 9999") is None
    assert await forwarding(tmp_path, None, {}) is None

    class Down:
        async def redirected(self, ids):
            raise ConnectionError("PBX gone")

    from tests.test_approval import BRIEF, manager_for
    manager, _ = manager_for(tmp_path)
    manager.ari = Down()
    call = manager.start_call("0255500001", BRIEF, run_at=time.time() + 3600)
    await manager._note_forwarding(call, dialled)  # never raises into the call
    assert "forwarded" not in call.schedule
    await manager.hang_up(call.id)


async def test_pbx_forwards_are_kept_for_a_call_that_never_connected(tmp_path):
    dialled = fed([{"type": "Dial", "caller": OTHER, "peer": TRUNK, "forward": "7998", "dialstatus": "CANCEL",
                    "forwarded": ch("9.1", "Local/7998@from-internal-0000002e;1")},
                   {"type": "Dial", "caller": OTHER, "peer": TRUNK, "forward": "Local/7990@from-internal",
                    "dialstatus": "CANCEL"}])
    found = await forwarding(tmp_path, dialled, {}, up=False)
    assert found == {"pbx": ["7998", "Local7990"], "hops": 2}
