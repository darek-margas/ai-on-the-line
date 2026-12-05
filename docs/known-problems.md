# Known problems

Things that are wrong or weaker than they should be, known, and not fixed yet. Each page's own "Not done yet" section lists what is missing from a feature; this page is for problems that cut across them.

Most of the entries below came out of a code review on 5 December 2026.

## Access and tokens

**The browser cookie is the token itself.** Signing in on a page stores the access or approval token in a cookie for 90 days (`HttpOnly`, `SameSite=Lax`). Signing out clears the cookie in that browser and nothing else: a copy of the value keeps working until the token in `.env` is changed. A random session id that the server can forget would fix that. It matters most for the approval token.

**One access token opens everything.** The same token places calls over MCP, reads transcripts and call pages, and downloads recordings. A client that only needs to place calls can also read every past call. Separate tokens for placing calls, reading results and fetching recordings are not built.

**Proxy headers are taken as sent.** `X-Forwarded-Host` is used when checking that a form was posted from the agent's own pages, and `X-Forwarded-Proto` decides whether the cookie is marked `Secure`. Both are trusted from any client. Behind a reverse proxy, have the proxy overwrite them. A browser form can't set either, so this is about what else can reach the port.

**No limit on sign-in attempts.** A wrong token is logged and refused, as often as someone likes. The tokens are long and random, which is the only defence.

## Campaigns and callbacks

**A matched callback is not a verified caller.** A callback is tied to a call by the number it came from or by the business name the caller gave. Caller ID can be forged and business names are public, so someone else can get their words attached to a real call. They are stored and shown as a caller's words, a return call needs the owner's approval, and it only ever dials the number dialled before. The pages don't yet say "matched by number" or "matched by name" next to a callback.

**A callback can be attached to a call that hasn't been dialled.** The match looks at every call in the campaign, newest first, without checking that it was dialled. With a retry or a second call scheduled to the same place, the callback lands on the one that hasn't happened.

**The return-call limits are per day, and their names don't say so.** `CALLBACK_RETURNS_PER_CALL=1` means one return call per original call in any 24 hours, not one ever.

**`CALLBACK_NEVER` can't be emptied.** Setting it to nothing brings back the built-in list. It can be replaced by another list, not switched off.

**A one-word name is matched approximately.** The code comment says a single word has to be the callee's whole name. It is compared with the whole name by similarity, so a near spelling passes. That is wanted for what Whisper writes, and looser than the comment claims.

**What the caller said still reaches the model on a return call.** It is kept in a field of its own (`caller_said`), flattened to one line per item, and shown in a marked section apart from the owner's context. That stops a caller's words from posing as part of the brief. It does not stop a model from being swayed by them. What holds is outside the model: the owner approves the call, and it dials only the original number.

---

Part of [AI on the Line](https://github.com/darek-margas/ai-on-the-line) by Darek Margas. This page is licensed under [CC BY-SA 4.0](LICENSE.md).
