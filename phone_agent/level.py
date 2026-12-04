# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Darek Margas. See NOTICE.
"""Levelling a call's recording with aotl-level (leveller/aotl-level.c).

The PBX records each side of a call on its own (<id>-rx.wav, <id>-tx.wav) next
to the mix (<id>.wav). When a call ends, the two sides are levelled and mixed
again here, reading the PBX's files through the recordings mount.

Where the result goes depends on that mount:

- read-only (the default): into the agent's own data folder,
  recordings/<id>.wav. The PBX's files are not touched, and the play button in
  the PBX's call history plays whatever the PBX made.
- read-write: it replaces <id>.wav on the PBX, and the mix it replaces is kept
  as <id>-raw.wav, so the PBX's call history plays the levelled recording too.

Any failure leaves things as they were: the agent serves the PBX's file.
"""

import asyncio
import logging
import os
import shutil
import time

from .config import Config

log = logging.getLogger(__name__)

# The PBX closes the files a moment after hang-up; over NFS they also show up late.
SIDES_WAIT_SECONDS = 90
SETTLE_SECONDS = 3
# Half an hour of call takes a few seconds. This is for a mount that has hung.
LEVEL_TIMEOUT_SECONDS = 300


def levelled_copy(cfg: Config, relative: str) -> str:
    """Where the agent keeps its own levelled copy of a recording."""
    return os.path.join(cfg.data_dir, "recordings", os.path.basename(relative))


def recording_file(cfg: Config, relative: str) -> str:
    """The file to play or send for a call: our levelled copy if there is one,
    else the PBX's."""
    own = levelled_copy(cfg, relative)
    return own if os.path.isfile(own) else os.path.join(cfg.recordings_dir, relative)


def find_leveller(cfg: Config) -> str | None:
    if cfg.leveller.lower() in ("", "off", "false", "no"):
        return None
    return shutil.which(cfg.leveller)


def writable(folder: str) -> bool:
    """Whether the recordings mount lets us write: the installer's --nfs=rw."""
    return os.access(folder, os.W_OK)


async def _settled(path: str, timeout: float, settle: float) -> bool:
    """True once the file exists and its size has stopped changing."""
    deadline = time.monotonic() + timeout
    last = -1
    while time.monotonic() < deadline:
        try:
            size = os.path.getsize(path)
        except OSError:
            size = -1
        if size > 0 and size == last:
            return True
        last = size
        await asyncio.sleep(settle)
    return False


async def _run(command: list[str], timeout: float) -> tuple[int, str, str]:
    process = await asyncio.create_subprocess_exec(
        *command, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(process.communicate(), timeout)
    except TimeoutError:
        process.kill()
        await process.wait()
        raise
    return process.returncode or 0, out.decode(errors="replace"), err.decode(errors="replace")


def prune_copies(cfg: Config) -> int:
    """Delete our levelled copies older than LEVELLED_KEEP_DAYS. 0 keeps them."""
    if cfg.levelled_keep_days <= 0:
        return 0
    folder = os.path.join(cfg.data_dir, "recordings")
    cutoff = time.time() - cfg.levelled_keep_days * 86400
    gone = 0
    try:
        names = os.listdir(folder)
    except OSError:
        return 0
    for name in names:
        path = os.path.join(folder, name)
        try:
            if name.endswith((".wav", ".part")) and os.path.getmtime(path) < cutoff:
                os.remove(path)
                gone += 1
        except OSError:
            pass
    return gone


async def level_recording(cfg: Config, call_id: str, relative: str, wait: float = SIDES_WAIT_SECONDS,
                          settle: float = SETTLE_SECONDS) -> str | None:
    """Level one call's recording. Returns the levelled file, or None when it
    wasn't done (no leveller, no separate sides, or a failure). Never raises."""
    try:
        binary = find_leveller(cfg)
        if not (binary and cfg.recordings_dir and relative):
            return None
        mix = os.path.join(cfg.recordings_dir, relative)
        base = mix[: -len(".wav")]
        sides = [base + "-rx.wav", base + "-tx.wav"]
        for side in sides:
            if not await _settled(side, wait, settle):
                log.info("call %s: no separate recording of each side (%s); not levelled",
                         call_id, os.path.basename(side))
                return None
        folder = os.path.dirname(mix)
        on_pbx = writable(folder)
        if on_pbx:
            # The PBX's own script may still be moving the mix about.
            await _settled(mix, wait, settle)
            target = base + ".levelled.wav"
        else:
            target = levelled_copy(cfg, relative)
            os.makedirs(os.path.dirname(target), exist_ok=True)
        code, out, err = await _run([binary, "-o", target, *sides], LEVEL_TIMEOUT_SECONDS)
        if code != 0:
            log.warning("call %s: levelling failed (%d): %s", call_id, code, err.strip()[:300])
            return None
        for line in out.splitlines():
            log.info("call %s: levelled, %s", call_id, line.strip())
        if on_pbx:
            raw = base + "-raw.wav"
            if os.path.isfile(mix) and not os.path.exists(raw):
                os.rename(mix, raw)  # the mix as recorded is kept
            os.replace(target, mix)
            return mix
        gone = await asyncio.to_thread(prune_copies, cfg)
        if gone:
            log.info("removed %d levelled recording(s) older than %d days", gone, cfg.levelled_keep_days)
        return target
    except Exception:
        log.warning("call %s: levelling failed", call_id, exc_info=True)
        return None
