# Recordings and levelling

Every call the agent makes or answers is recorded by the PBX. This page covers what gets recorded, how the two sides are levelled, the two ways of sharing the files with the agent, and what each one lets the agent's host do to your PBX.

## What the PBX records

The dialplan in [`asterisk/extensions_custom.conf`](../asterisk/extensions_custom.conf) runs MixMonitor on each agent call. It writes three files into `/var/spool/asterisk/monitor/phone-agent/`, named after the call ID:

| File | What it is |
| --- | --- |
| `<id>-rx.wav` | What came from the other side, as the PBX received it |
| `<id>-tx.wav` | What the agent sent to the line |
| `<id>.wav` | Both mixed. After levelling, this is the levelled version |
| `<id>-raw.wav` | The mix as recorded, kept when `<id>.wav` is replaced |

All are 16-bit mono PCM at the line's rate, 8 kHz on an ordinary trunk. That is about 1 MB a minute per file.

## Why the sides are levelled separately

On a phone call one side is usually quieter than the other. On the call I used to check this, the callee's speech measured -29 dBFS and Piper's -14.5: a 15 dB gap. In the plain mix you turn the volume up to hear the person and the agent then shouts.

A mix can't be fixed afterwards, because both voices share one track. So each side is recorded on its own, brought to the same loudness, and mixed again.

## aotl-level

[`leveller/aotl-level.c`](../leveller/aotl-level.c) does that. It is one C file, about 700 lines with its comments, with no dependencies beyond the C library.

```
aotl-level -o out.wav [-t dBFS] [--skip from-to ...] side1.wav side2.wav [side3.wav ...]
```

For each input it applies a 120 Hz highpass, measures how loud the speech is, and applies one gain for the whole side so that speech lands on the target (-20 dBFS unless `-t` says otherwise). A limiter with 5 ms of look-ahead holds peaks under -1 dBFS. The sides are added and limited once more.

The measurement is what differs from the sox chain it replaces. sox's `gain -n` normalises to the loudest sample, so one click on the line sets the gain for the whole side and the speech after it stays quiet. aotl-level measures in 400 ms blocks and leaves out three kinds:

- blocks under -50 dBFS, which are silence or line noise;
- blocks more than 10 dB under the average of the rest, which are pauses. Without this a side that mostly listens would measure quieter than one that mostly talks;
- blocks more than 10 dB over the median, which are clicks and bangs.

`--skip 12.5-940` leaves a time range out of the measurement. It is meant for hold music, which is often louder than the person who answers after it. The agent doesn't pass hold periods yet, so on a call with a long queue the music still counts.

The gain is limited to between -20 and +30 dB. A side with nothing above -50 dBFS is left as it is.

It reads the inputs twice and keeps nothing in memory but the block list. A 32-minute call took 4 seconds and 3 MB over NFS.

The output goes to `out.wav.part` and is renamed at the end. On any error it writes nothing, removes the `.part` file, prints one line to stderr and exits with 1; bad arguments give 2. A file already at `out.wav` survives a failed run.

It accepts only 16-bit mono PCM, with all inputs at one sample rate. The sizes in a WAV header are checked against the length of the file. A recording that was never closed, with 0 as its data length, is read to the end of the file.

### Building it

The Docker image builds it in a separate stage and carries only the binary over, so the image has no compiler. Nothing to do there.

By hand, on any Linux:

```bash
cc -std=c11 -O2 -Wall -Wextra -o aotl-level leveller/aotl-level.c -lm
```

The tests in [`tests/test_leveller.py`](../tests/test_leveller.py) build it with the address and undefined-behaviour sanitizers and run it on generated audio, on files that must be refused, and on 300 WAV headers with bytes changed at random. They are skipped where there is no C compiler.

## Who levels, and what is shared

There are two set-ups. `setup-pbx.sh --nfs` asks which one you want; `--nfs-ro` and `--nfs-rw` choose without asking, and `--nfs` with nobody at the terminal takes the first.

| | Read-only share (`--nfs-ro`) | Read-write share (`--nfs-rw`) |
| --- | --- | --- |
| What is exported | All of `/var/spool/asterisk/monitor` | Only `/var/spool/asterisk/monitor/phone-agent` |
| The agent's host can | Read every recording on the PBX | Read, change and delete the agent's own recordings; sees no others |
| The PBX levels with | `aotl-level` if installed there, else sox | Nothing |
| The agent levels | Yes, into its own `/data/recordings/` | Yes, and replaces `<id>.wav` on the PBX |
| Play button in FreePBX call history | The PBX's version | The agent's version |
| The agent's call page and emails | The agent's version | The agent's version |
| sox needed on the PBX | Yes, unless `aotl-level` is installed there | No |
| Extra disk on the agent's host | About 1 MB per minute of calls | None |

Read-only is the default because it gives the agent's host no way to change anything on the phone system. Its cost is that FreePBX's call history plays the sox version, and that each levelled call is stored twice.

Read-write puts the better recording where FreePBX plays it and needs no sox. Its cost is that a compromised agent host could alter or delete the agent's call recordings. The share is narrowed to the one folder for that reason, and other recordings on the PBX are not exported at all. The agent's `sample` tool can then no longer read FreePBX's own recordings from the mount; copy a file into `./data` to use it there.

The two exports are never set up together. On NFSv4 a share inside another share of the same disk is reached through the outer one and takes its options, so a read-write `phone-agent` inside a read-only `monitor` would stay read-only. The installer removes the other line from `/etc/exports` when you switch, says so in its plan first, and keeps a copy of the file as `/etc/exports.ai-on-the-line.bak`.

Both exports use `all_squash` with the asterisk uid and gid. Whatever user reads or writes from the agent's host, the PBX treats it as asterisk, and files the agent writes back are owned by asterisk.

### Setting it up

On the PBX:

```bash
./setup-pbx.sh --agent-host 192.0.2.20 --nfs
```

It prints the plan, asks the question, writes the export line, and records the choice in `/etc/asterisk/ai-on-the-line-recording.conf` (`LEVEL=pbx` or `LEVEL=agent`), which `agent-recording-finish` reads after each call. At the end it prints the `/etc/fstab` line and the compose volume for the agent's host.

For read-only those are:

```bash
echo "pbx.lan:/var/spool/asterisk/monitor /mnt/freepbx-monitor nfs ro,soft,timeo=50,retrans=2,_netdev,nofail,x-systemd.automount 0 0" >> /etc/fstab
mkdir -p /mnt/freepbx-monitor && systemctl daemon-reload
```

```yaml
      - /mnt/freepbx-monitor:/recordings:ro
```

For read-write:

```bash
echo "pbx.lan:/var/spool/asterisk/monitor/phone-agent /mnt/freepbx-monitor/phone-agent nfs rw,soft,timeo=50,retrans=2,_netdev,nofail,x-systemd.automount 0 0" >> /etc/fstab
mkdir -p /mnt/freepbx-monitor/phone-agent && systemctl daemon-reload
```

```yaml
      - /mnt/freepbx-monitor/phone-agent:/recordings/phone-agent
```

In both cases `RECORDINGS_DIR=/recordings` goes in `.env`. The agent looks for `phone-agent/<id>.wav` under it, so the read-write share is mounted one level down, at `/recordings/phone-agent`.

Bind the mounted folder itself, as above, and not its parent `/mnt/freepbx-monitor`. With `x-systemd.automount` the folder is mounted the first time something reads it. Docker reads the folder it binds when the container starts, which triggers the mount; a mount point somewhere below the bound folder would be triggered inside the container, where it doesn't appear.

Section 12 of the [PBX guide](asterisk-freepbx.md#12-recordings-in-the-container) has the same steps by hand, with the reasons for each mount option.

### Switching

Run the installer again with the other option. Then on the agent's host stop the agent, unmount the old mount, change the `/etc/fstab` line, `systemctl daemon-reload`, change the volume line in `docker-compose.yml` to the one for the new mode, and `docker compose up -d`.

After the switch the agent's log should say where levelled copies go, and after the next call the PBX should have the four files:

```
recordings: levelled here with /usr/local/bin/aotl-level; levelled copies go back to the PBX
```

```bash
ls -la /var/spool/asterisk/monitor/phone-agent/<id>*
```

`<id>.wav` is the levelled version, `<id>-raw.wav` the mix as recorded, both owned by asterisk. I switched my own FreePBX 17 this way on 4 December 2026 and the first call after it came out like that, with the play button in call history pointing at the levelled file.

Going from read-write back to read-only, calls levelled in the meantime keep the agent's version as `<id>.wav` on the PBX. Nothing is converted back.

### What the agent does after a call

When a call that connected ends, the agent waits for `<id>-rx.wav` and `<id>-tx.wav` to stop growing (up to 90 seconds), runs `aotl-level` on them with a five-minute limit, and then sends the email report if one is due.

It checks whether it may write to the recordings folder. If so, it writes `<id>.levelled.wav` there, renames the PBX's `<id>.wav` to `<id>-raw.wav` unless that name is taken, and moves the levelled file into place. If not, the result goes to `/data/recordings/<id>.wav`.

The call page, the downloads, the test sample and the email all use the agent's levelled copy when there is one, and the PBX's `<id>.wav` otherwise.

The log has one line at start-up saying which way it is set up, and three per levelled call:

```
recordings: levelled here with /usr/local/bin/aotl-level; levelled copies go to /data/recordings
call 381b937d-…: levelled, input 1: speech at -29.2 dBFS, gain +9.2 dB
call 381b937d-…: levelled, input 2: speech at -14.5 dBFS, gain -5.5 dB
call 381b937d-…: levelled, output: 332.3 seconds at 8000 Hz, limiter took off up to 2.9 dB
```

Input 1 is the other side, input 2 the agent.

### When it fails

Nothing is lost. If `aotl-level` is missing, refuses a file, exits with an error or runs past its time limit, the agent logs `levelling failed` with the reason and serves the PBX's `<id>.wav` as before. If the two side files never appear, which is the case on a PBX whose dialplan predates them, it logs that and does nothing.

With a read-write share and `LEVEL=agent`, a call recorded while the agent is down stays unlevelled: the PBX doesn't do it and the agent doesn't go back over old calls. Run `aotl-level` on the two side files by hand if you need one of them.

### Settings

| `.env` | Default | Meaning |
| --- | --- | --- |
| `RECORDINGS_DIR` | empty | Where the PBX's recordings are mounted in the container. Empty: no player, no levelling |
| `LEVELLER` | `aotl-level` | The program to run. `off` leaves levelling to the PBX |
| `LEVELLED_KEEP_DAYS` | `0` | Read-only share only: delete the agent's own levelled copies after this many days. 0 keeps them |

`LEVELLED_KEEP_DAYS` never touches files on the PBX. A call whose copy was deleted plays the PBX's version again.

## aotl-level on the PBX

With the read-only share, the PBX still makes the file its own call history plays. It does that with sox unless it finds `/usr/local/bin/aotl-level`, in which case it uses that.

No binary is shipped for this. A phone system is a poor place to download executables onto, and the script that would run it is 54 lines you can read. If you want it there, build it on the PBX or on a machine with the same architecture and C library:

```bash
apt-get install -y gcc libc6-dev
cc -std=c11 -O2 -Wall -Wextra -o /usr/local/bin/aotl-level aotl-level.c -lm
```

`./setup-pbx.sh --check` reports which of the three is in use: the agent, `aotl-level` on the PBX, or sox.

## Not done yet

- The installer's question and its two export lines have only been run in a sandbox. My PBX was set up by hand and switched by hand, following the steps on this page.
- Hold music is measured with the speech. The program has `--skip` for it; the agent doesn't yet pass the hold periods it knows from the call.
- One gain per side for the whole call. If a second person takes the handset and speaks much more quietly, they stay quieter.
- The levelled copy is a WAV. A 100-minute call is about 100 MB and over the email attachment limit either way.
