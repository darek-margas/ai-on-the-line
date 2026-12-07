# Known problems

Things that are wrong or weaker than they should be, known, and not fixed yet. Each page's own "Not done yet" section lists what is missing from a feature; this page is for problems that cut across them.

Most of the entries below came out of two code reviews on 5 December 2026.

## Access and tokens

**The browser cookie is the token itself.** Signing in on a page stores the access or approval token in a cookie for 90 days (`HttpOnly`, `SameSite=Lax`). Signing out clears the cookie in that browser and nothing else: a copy of the value keeps working until the token in `.env` is changed. A random session id that the server can forget would fix that. It matters most for the approval token.

**One access token opens everything.** The same token places calls over MCP, reads transcripts and call pages, and downloads recordings. A client that only needs to place calls can also read every past call. Separate tokens for placing calls, reading results and fetching recordings are not built.

**Proxy headers are taken as sent.** `X-Forwarded-Host` is used when checking that a form was posted from the agent's own pages, and `X-Forwarded-Proto` decides whether the cookie is marked `Secure`. Both are trusted from any client. Behind a reverse proxy, have the proxy overwrite them. A browser form can't set either, so this is about what else can reach the port.

**No limit on how much a client can queue.** `place_call` accepts any number of waiting calls and briefs of any length. A client with the access token can fill the home page's approval list and the database. Nothing dials without approval because of it.

**No limit on sign-in attempts.** A wrong token is logged and refused, as often as someone likes. The tokens are long and random, which is the only defence.

## Campaigns and callbacks

**A matched callback is not a verified caller.** A callback is tied to a call by the number it came from, by a number that call was forwarded to, or by the business name the caller gave. Caller ID can be forged and business names are public, so someone else can get their words attached to a real call. They are stored and shown as a caller's words, a return call needs the owner's approval, and it only ever dials the number dialled before. Only the incoming call's own page says how it was matched; the page of the call it was attached to doesn't.

**The return-call limits are per day, and their names don't say so.** `CALLBACK_RETURNS_PER_CALL=1` means one return call per original call in any 24 hours, not one ever.

**`CALLBACK_NEVER` can't be emptied.** Setting it to nothing brings back the built-in list. It can be replaced by another list, not switched off.

**A one-word name is matched approximately.** The code comment says a single word has to be the callee's whole name. It is compared with the whole name by similarity, so a near spelling passes. That is wanted for what Whisper writes, and looser than the comment claims.

**Adding a call to a campaign changes a call you already approved.** `add_to_campaign` works on a call that hasn't been dialled, approved or not. It appends the campaign's share list and the ring-back instruction. You approved that text on the campaign's page, not on the call's.

**The never-ring-back list matches whole words anywhere in a name.** "Tudor Court Motel", "Super 8 Motel" and "The Old Bank Hotel" contain "court", "super" and "bank", so a callback from them is never matched, even from the number dialled. `CALLBACK_NEVER` with a narrower list is the way round it.

**What the caller said still reaches the model on a return call.** It is kept in a field of its own (`caller_said`), flattened to one line per item, and shown in a marked section apart from the owner's context. That stops a caller's words from posing as part of the brief. It does not stop a model from being swayed by them. What holds is outside the model: the owner approves the call, and it dials only the original number.

## During a call

**Forward tracking has not seen a forwarded call.** What a call's `forwarded` holds was worked out from Asterisk's source and tested against made-up events. The first version read the wrong field and filed six calls as answered by our own number; that is fixed, but whether a given carrier sends `181`, a Diversion header or an asserted identity is unknown until a call shows it. On PJSIP the network's count is 1 however far the call went.

**Keypad tones can be cut short.** Without AMI, keys are pressed as tones in the audio. When a spoken line is queued behind them, the whole queue becomes interruptible, tones included, and a menu that keeps talking can pause one in the middle. With AMI set up this doesn't arise.

**A brief's text goes into the prompt as written.** The goal, the context and the question texts can hold line breaks and headings. They come from the client and are shown whole on the approval page, so this is the same trust as the brief itself. Rules in `must_not`, answers and notes are flattened to one line.

## The PBX installer

`asterisk/setup-pbx.sh` has not been reworked after the review. None of these were run; they were read from the script.

- Running it again with another `--agent-host` leaves the old host's NFS export and its entry in the FreePBX Trusted zone. Remove both by hand.
- Several steps print `ok`, or nothing, when the command behind them failed: writing a dialplan file, `fwconsole reload`, `fwconsole firewall trust`, installing the recording finisher, the NFS export. The check at the end catches a missing context or ARI user, not these.
- Where Asterisk doesn't run as the `asterisk` user, the NFS step writes an export line with empty `anonuid` and `anongid` to `/etc/exports` and leaves it there.
- The recording finisher is downloaded from `main` with no checksum and installed straight onto its path.
- The plan it prints first doesn't mention that it sets the HTTP bind address to `0.0.0.0`, adds the agent's host to the Trusted zone, or downloads the finisher. `--uninstall` leaves the host trusted and doesn't say so.
- `load_contacts.php` empties the contact group before it has checked the new list, so a malformed list leaves the group empty.

## Build

**A rebuild of the same commit can give a different image.** The Dockerfile pins the base image by digest and says a rebuild gives the same image. `requirements.txt` gives version ranges and there is no lock file, so the Python packages can differ.

---

Part of [AI on the Line](https://github.com/darek-margas/ai-on-the-line) by Darek Margas. This page is licensed under [CC BY-SA 4.0](LICENSE.md).
