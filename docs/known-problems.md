# Known problems

Things that are wrong or weaker than they should be, known, and not fixed yet. Each page's own "Not done yet" section lists what is missing from a feature; this page is for problems that cut across them.

Most of the entries below came out of a code review on 5 December 2026.

## Access and tokens

**The browser cookie is the token itself.** Signing in on a page stores the access or approval token in a cookie for 90 days (`HttpOnly`, `SameSite=Lax`). Signing out clears the cookie in that browser and nothing else: a copy of the value keeps working until the token in `.env` is changed. A random session id that the server can forget would fix that. It matters most for the approval token.

**One access token opens everything.** The same token places calls over MCP, reads transcripts and call pages, and downloads recordings. A client that only needs to place calls can also read every past call. Separate tokens for placing calls, reading results and fetching recordings are not built.

**Proxy headers are taken as sent.** `X-Forwarded-Host` is used when checking that a form was posted from the agent's own pages, and `X-Forwarded-Proto` decides whether the cookie is marked `Secure`. Both are trusted from any client. Behind a reverse proxy, have the proxy overwrite them. A browser form can't set either, so this is about what else can reach the port.

**No limit on sign-in attempts.** A wrong token is logged and refused, as often as someone likes. The tokens are long and random, which is the only defence.

---

Part of [AI on the Line](https://github.com/darek-margas/ai-on-the-line) by Darek Margas. This page is licensed under [CC BY-SA 4.0](LICENSE.md).
