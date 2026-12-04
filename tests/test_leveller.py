# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Darek Margas. See NOTICE.
"""leveller/aotl-level.c, built here with the address and undefined-behaviour
sanitizers. Skipped where there is no C compiler (AOTL_LEVEL names a binary to
test instead)."""

import asyncio
import dataclasses
import math
import os
import random
import shutil
import struct
import subprocess
import wave
from pathlib import Path

import pytest

from phone_agent import level as level_mod
from phone_agent.level import level_recording, levelled_copy, prune_copies, recording_file
from tests.test_call_flow import make_config

SOURCE = Path(__file__).parent.parent / "leveller" / "aotl-level.c"
RATE = 8000
CEILING = 29500  # -1 dBFS is 29204; a little room for rounding


@pytest.fixture(scope="session")
def binary(tmp_path_factory):
    given = os.environ.get("AOTL_LEVEL")
    if given:
        return given
    cc = shutil.which("cc") or shutil.which("gcc") or shutil.which("clang")
    if not cc:
        pytest.skip("no C compiler")
    out = tmp_path_factory.mktemp("leveller") / "aotl-level"
    base = [cc, "-std=c11", "-O1", "-g", "-Wall", "-Wextra", "-Werror", "-o", str(out), str(SOURCE), "-lm"]
    built = subprocess.run(base[:7] + ["-fsanitize=address,undefined", "-fno-sanitize-recover=all"] + base[7:],
                           capture_output=True, text=True)
    if built.returncode != 0:  # a compiler without the sanitizer libraries
        built = subprocess.run(base, capture_output=True, text=True)
    assert built.returncode == 0, built.stderr
    return str(out)


def tone(seconds, dbfs, hz=300, rate=RATE):
    amp = 32767 * 10 ** (dbfs / 20)
    return [round(amp * math.sin(2 * math.pi * hz * n / rate)) for n in range(int(seconds * rate))]


def quiet(seconds, rate=RATE):
    return [0] * int(seconds * rate)


def write_wav(path, samples, rate=RATE):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(struct.pack(f"<{len(samples)}h", *samples))
    return path


def read_wav(path):
    with wave.open(str(path), "rb") as w:
        assert (w.getnchannels(), w.getsampwidth()) == (1, 2)
        return list(struct.unpack(f"<{w.getnframes()}h", w.readframes(w.getnframes()))), w.getframerate()


def level(samples, start, end, rate=RATE):
    """Peak level in dBFS of a tone between two times: what tone() was given."""
    part = samples[int(start * rate):int(end * rate)]
    rms = math.sqrt(sum(s * s for s in part) / len(part))
    return 20 * math.log10(rms * math.sqrt(2) / 32767)


def run(binary, *args):
    done = subprocess.run([binary, *map(str, args)], capture_output=True, text=True, timeout=120)
    assert "Sanitizer" not in done.stderr and "runtime error" not in done.stderr, done.stderr
    return done


# A tone's RMS is 3 dB under its peak, so a side levelled to -20 dBFS has peaks at -17.
TARGET_PEAK = -17.0


def test_a_quiet_side_and_a_loud_side_come_out_the_same(binary, tmp_path):
    rx = write_wav(tmp_path / "rx.wav", tone(4, -38) + quiet(4))
    tx = write_wav(tmp_path / "tx.wav", quiet(4) + tone(4, -9))
    done = run(binary, "-o", tmp_path / "out.wav", rx, tx)
    assert done.returncode == 0, done.stderr
    out, rate = read_wav(tmp_path / "out.wav")
    assert rate == RATE and len(out) == 8 * RATE
    assert abs(level(out, 1, 3) - TARGET_PEAK) < 1.0
    assert abs(level(out, 5, 7) - TARGET_PEAK) < 1.0
    assert "input 1: speech at" in done.stdout and "gain +" in done.stdout
    assert not (tmp_path / "out.wav.part").exists()


def test_one_click_does_not_decide_the_gain(binary, tmp_path):
    """Normalising to the peak, as sox's gain -n does, leaves this side as quiet as it came."""
    side = tone(6, -40)
    side[100] = 32767
    side[101] = -32768
    done = run(binary, "-o", tmp_path / "out.wav", write_wav(tmp_path / "rx.wav", side))
    assert done.returncode == 0, done.stderr
    out, _ = read_wav(tmp_path / "out.wav")
    assert abs(level(out, 2, 5) - TARGET_PEAK) < 1.0
    assert max(abs(s) for s in out) <= CEILING


def test_pauses_do_not_pull_the_measurement_down(binary, tmp_path):
    # One side talks all the time, the other one second in five: same speech level, same result.
    talker = write_wav(tmp_path / "a.wav", tone(20, -30))
    listener = write_wav(tmp_path / "b.wav", (quiet(4) + tone(1, -30, hz=500)) * 4)
    assert run(binary, "-o", tmp_path / "a.out.wav", talker).returncode == 0
    assert run(binary, "-o", tmp_path / "b.out.wav", listener).returncode == 0
    a, _ = read_wav(tmp_path / "a.out.wav")
    b, _ = read_wav(tmp_path / "b.out.wav")
    assert abs(level(a, 5, 6) - level(b, 4.3, 4.7)) < 1.5


def test_both_sides_loud_at_once_does_not_clip(binary, tmp_path):
    rx = write_wav(tmp_path / "rx.wav", tone(3, -1, hz=300))
    tx = write_wav(tmp_path / "tx.wav", tone(3, -1, hz=440))
    done = run(binary, "-t", "-6", "-o", tmp_path / "out.wav", rx, tx)
    assert done.returncode == 0, done.stderr
    out, _ = read_wav(tmp_path / "out.wav")
    assert max(abs(s) for s in out) <= CEILING
    assert max(abs(s) for s in out) > 20000  # limited, not just turned down
    assert "limiter took off up to" in done.stdout


def test_the_output_is_as_long_as_the_longest_side_and_takes_three(binary, tmp_path):
    a = write_wav(tmp_path / "a.wav", tone(2, -20))
    b = write_wav(tmp_path / "b.wav", tone(5.3, -20, hz=500))
    c = write_wav(tmp_path / "c.wav", tone(1, -20, hz=700))
    assert run(binary, "-o", tmp_path / "out.wav", a, b, c).returncode == 0
    out, _ = read_wav(tmp_path / "out.wav")
    assert len(out) == int(5.3 * RATE)
    assert abs(level(out, 3, 5) - TARGET_PEAK) < 1.0  # the end of the longest side is all there


def test_skip_keeps_hold_music_out_of_the_measurement(binary, tmp_path):
    side = write_wav(tmp_path / "rx.wav", tone(20, -8, hz=440) + tone(6, -36))
    assert run(binary, "-o", tmp_path / "plain.wav", side).returncode == 0
    assert run(binary, "-o", tmp_path / "skipped.wav", "--skip", "0-20", side).returncode == 0
    plain, _ = read_wav(tmp_path / "plain.wav")
    skipped, _ = read_wav(tmp_path / "skipped.wav")
    assert level(plain, 22, 25) < -35  # the music set the level; the officer stays quiet
    assert abs(level(skipped, 22, 25) - TARGET_PEAK) < 1.0
    assert max(abs(s) for s in skipped) <= CEILING  # and the music is held under the ceiling


def test_silence_is_left_alone(binary, tmp_path):
    done = run(binary, "-o", tmp_path / "out.wav", write_wav(tmp_path / "rx.wav", quiet(2)),
               write_wav(tmp_path / "tx.wav", quiet(3)))
    assert done.returncode == 0 and "no speech found" in done.stdout
    out, _ = read_wav(tmp_path / "out.wav")
    assert len(out) == 3 * RATE and not any(out)


def test_sixteen_kilohertz(binary, tmp_path):
    side = write_wav(tmp_path / "rx.wav", tone(4, -33, rate=16000), rate=16000)
    assert run(binary, "-o", tmp_path / "out.wav", side).returncode == 0
    out, rate = read_wav(tmp_path / "out.wav")
    assert rate == 16000 and abs(level(out, 1, 3, rate=16000) - TARGET_PEAK) < 1.0


def test_a_recording_that_was_never_closed(binary, tmp_path):
    """MixMonitor killed mid-call leaves 0 as the data length."""
    good = write_wav(tmp_path / "good.wav", tone(3, -30)).read_bytes()
    broken = tmp_path / "rx.wav"
    broken.write_bytes(good[:40] + struct.pack("<I", 0) + good[44:])
    assert run(binary, "-o", tmp_path / "out.wav", broken).returncode == 0
    out, _ = read_wav(tmp_path / "out.wav")
    assert len(out) == 3 * RATE


def bad_wavs(tmp_path):
    good = write_wav(tmp_path / "good.wav", tone(1, -20)).read_bytes()
    stereo = tmp_path / "stereo.wav"
    with wave.open(str(stereo), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(b"\0" * 400)
    eight_bit = tmp_path / "8bit.wav"
    with wave.open(str(eight_bit), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(1)
        w.setframerate(RATE)
        w.writeframes(b"\x80" * 400)
    (tmp_path / "text.wav").write_text("not audio at all, but longer than a header would be")
    (tmp_path / "short.wav").write_bytes(good[:20])
    (tmp_path / "empty.wav").write_bytes(b"")
    (tmp_path / "ulaw.wav").write_bytes(good[:20] + struct.pack("<H", 7) + good[22:])
    return [stereo, eight_bit, tmp_path / "text.wav", tmp_path / "short.wav", tmp_path / "empty.wav",
            tmp_path / "ulaw.wav", tmp_path / "missing.wav"]


def test_anything_but_16_bit_mono_pcm_is_refused_and_nothing_is_written(binary, tmp_path):
    good = write_wav(tmp_path / "ok.wav", tone(1, -20))
    for bad in bad_wavs(tmp_path):
        done = run(binary, "-o", tmp_path / "out.wav", good, bad)
        assert done.returncode == 1, bad.name
        assert bad.name in done.stderr
        assert not (tmp_path / "out.wav").exists() and not (tmp_path / "out.wav.part").exists()


def test_sides_at_different_rates_are_refused(binary, tmp_path):
    a = write_wav(tmp_path / "a.wav", tone(1, -20))
    b = write_wav(tmp_path / "b.wav", tone(1, -20, rate=16000), rate=16000)
    done = run(binary, "-o", tmp_path / "out.wav", a, b)
    assert done.returncode == 1 and "sample rate differs" in done.stderr


def test_a_failure_keeps_the_file_that_was_there(binary, tmp_path):
    out = tmp_path / "out.wav"
    out.write_bytes(b"the recording from before")
    assert run(binary, "-o", out, tmp_path / "missing.wav").returncode == 1
    assert out.read_bytes() == b"the recording from before"


def test_bad_arguments(binary, tmp_path):
    side = write_wav(tmp_path / "rx.wav", tone(1, -20))
    for args in (["-o", tmp_path / "o.wav"], [side], ["-o", tmp_path / "o.wav", "--skip", "5-2", side],
                 ["-o", tmp_path / "o.wav", "--skip", "abc", side], ["-o", tmp_path / "o.wav", "-t", "3", side],
                 ["-o", tmp_path / "o.wav", "--nope", side], ["-o", tmp_path / "o.wav"] + [side] * 9):
        assert run(binary, *args).returncode == 2, args
    assert not (tmp_path / "o.wav").exists()
    assert run(binary, "--version").stdout.startswith("aotl-level ")


def test_a_damaged_header_never_crashes_it(binary, tmp_path):
    """300 files with a few header bytes changed: each is levelled or refused,
    and the sanitizers see no bad read."""
    extra = b"LIST" + struct.pack("<I", 10) + b"INFOabcdef"  # a chunk before the data, as some writers add
    good = write_wav(tmp_path / "good.wav", tone(0.5, -20)).read_bytes()
    good = good[:36] + extra + good[36:]
    rng = random.Random(4)
    for n in range(300):
        data = bytearray(good)
        for _ in range(rng.randint(1, 4)):
            data[rng.randrange(0, 62)] = rng.randrange(256)
        if n % 10 == 0:
            data = data[:rng.randrange(0, len(data))]
        path = tmp_path / "fuzz.wav"
        path.write_bytes(bytes(data))
        done = run(binary, "-o", tmp_path / "fuzz.out.wav", path)
        assert done.returncode in (0, 1), (n, done.returncode, done.stderr)


# ---- the agent running it (phone_agent/level.py) ----

CALL = "0b8f4a52-1111-4222-8333-444455556666"
REL = f"phone-agent/{CALL}.wav"


def pbx_folder(tmp_path, sides=True):
    """A recordings mount as the PBX leaves it after a call."""
    folder = tmp_path / "monitor" / "phone-agent"
    folder.mkdir(parents=True)
    write_wav(folder / f"{CALL}.wav", tone(2, -30) + tone(2, -9))
    if sides:
        write_wav(folder / f"{CALL}-rx.wav", tone(2, -30) + quiet(2))
        write_wav(folder / f"{CALL}-tx.wav", quiet(2) + tone(2, -9))
    return folder


def config(tmp_path, **changes):
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    return dataclasses.replace(make_config(data), recordings_dir=str(tmp_path / "monitor"), **changes)


def do_level(cfg):
    return asyncio.run(level_recording(cfg, CALL, REL, wait=2, settle=0.05))


def test_read_only_mount_the_copy_goes_to_the_data_folder(binary, tmp_path, monkeypatch):
    folder = pbx_folder(tmp_path)
    before = {f.name: f.read_bytes() for f in folder.iterdir()}
    cfg = config(tmp_path, leveller=binary)
    monkeypatch.setattr(level_mod, "writable", lambda folder: False)
    assert recording_file(cfg, REL) == str(folder / f"{CALL}.wav")  # nothing of ours yet: the PBX's file
    out = do_level(cfg)
    assert out == levelled_copy(cfg, REL) == recording_file(cfg, REL)
    samples, _ = read_wav(out)
    assert abs(level(samples, 0.5, 1.5) - TARGET_PEAK) < 1.0 and abs(level(samples, 2.5, 3.5) - TARGET_PEAK) < 1.0
    assert {f.name: f.read_bytes() for f in folder.iterdir()} == before  # the PBX's files are as they were


def test_writable_mount_the_pbx_file_is_replaced_and_the_mix_kept(binary, tmp_path):
    folder = pbx_folder(tmp_path)
    mix = (folder / f"{CALL}.wav").read_bytes()
    cfg = config(tmp_path, leveller=binary)
    assert do_level(cfg) == str(folder / f"{CALL}.wav") == recording_file(cfg, REL)
    assert (folder / f"{CALL}-raw.wav").read_bytes() == mix
    samples, _ = read_wav(folder / f"{CALL}.wav")
    assert abs(level(samples, 0.5, 1.5) - TARGET_PEAK) < 1.0
    assert sorted(f.name for f in folder.iterdir()) == sorted(
        f"{CALL}{end}.wav" for end in ("", "-raw", "-rx", "-tx"))
    assert not (tmp_path / "data" / "recordings").exists()
    # Again, as after a restart: the raw mix from the first time is not overwritten.
    assert do_level(cfg) and (folder / f"{CALL}-raw.wav").read_bytes() == mix


def test_no_separate_sides_no_leveller_or_switched_off(binary, tmp_path):
    folder = pbx_folder(tmp_path, sides=False)
    mix = (folder / f"{CALL}.wav").read_bytes()
    assert do_level(config(tmp_path, leveller=binary)) is None
    (folder / f"{CALL}-rx.wav").write_bytes(mix)
    (folder / f"{CALL}-tx.wav").write_bytes(mix)
    assert do_level(config(tmp_path, leveller="off")) is None
    assert do_level(config(tmp_path, leveller="no-such-program-anywhere")) is None
    assert (folder / f"{CALL}.wav").read_bytes() == mix and not (folder / f"{CALL}-raw.wav").exists()


def test_a_leveller_that_fails_or_hangs_leaves_the_recording(tmp_path, monkeypatch):
    """No compiler needed: the program is stood in for."""
    folder = pbx_folder(tmp_path)
    mix = (folder / f"{CALL}.wav").read_bytes()
    monkeypatch.setattr(level_mod, "find_leveller", lambda cfg: "aotl-level")
    commands = []

    async def refuses(command, timeout):
        commands.append(command)
        return 1, "", "aotl-level: x-rx.wav: not 16-bit mono PCM"

    async def hangs(command, timeout):
        raise TimeoutError

    for stand_in in (refuses, hangs):
        monkeypatch.setattr(level_mod, "_run", stand_in)
        assert do_level(config(tmp_path)) is None
        assert (folder / f"{CALL}.wav").read_bytes() == mix
        assert not (folder / f"{CALL}-raw.wav").exists()
    assert commands[0][:2] == ["aotl-level", "-o"] and [os.path.normpath(c) for c in commands[0][3:]] == [
        str(folder / f"{CALL}-rx.wav"), str(folder / f"{CALL}-tx.wav")]


def test_old_copies_are_pruned_only_when_asked(tmp_path):
    cfg = config(tmp_path)
    folder = tmp_path / "data" / "recordings"
    folder.mkdir()
    old, new = folder / "old.wav", folder / "new.wav"
    old.write_bytes(b"x")
    new.write_bytes(b"x")
    long_ago = 1_700_000_000
    os.utime(old, (long_ago, long_ago))
    assert prune_copies(cfg) == 0 and old.exists()
    assert prune_copies(dataclasses.replace(cfg, levelled_keep_days=30)) == 1
    assert not old.exists() and new.exists()
