# Campaigns and callbacks

A campaign is a set of calls for one purpose, open for a few days. While it is open, the assistant that answers incoming calls knows that purpose, so a business ringing back gets asked the questions instead of being told "I'll pass on a message".

## Why

On 30 November 2026 the agent rang seven places about one night's accommodation. Two rang back. The motel rang from a mobile, the visitor centre from the number that had been dialled. Both reached the screener, which knew nothing about the calls, took a message, and the answers arrived a day late through me. The visitor centre hung up during the nine-second greeting.

The obvious fix is to let the screener look up the earlier call. I didn't build that. The screener talks to whoever rings, and anything it can read, a caller can talk it into saying.

## What the in-call model knows

With a campaign open and approved, the screener's brief gains:

- the purpose, one sentence written to be said aloud;
- the campaign's questions for someone returning a call;
- `incoming_share`, a short list of facts it may give a caller.

It gets no list of who was rung, no call's brief, answers or transcript, and no tool to fetch one. It is told to say it doesn't have other details in front of it, and never to confirm or deny that a particular business was rung.

The greeting is shortened to "Hi, {owner}'s assistant speaking. How can I help?" while a campaign is live.

## Which call a callback belongs to

That is worked out in code after the caller has hung up ([`phone_agent/campaigns.py`](../phone_agent/campaigns.py)). No model reads the caller's words to decide it.

1. If the caller's number is one the campaign dialled, that call is the match.
2. Otherwise the organisation the caller named is compared with each callee's name. It must score at least `CALLBACK_THRESHOLD` and lead the next-best place by `CALLBACK_MARGIN`. Two places that sound alike give no match.

One word is not enough for a name match unless it is the callee's whole name: "a motel" matched the only motel in the campaign until a test caught it.

Never matched: a caller naming a bank, a tax office, a telco or anything else on the `CALLBACK_NEVER` list, calls placed to such organisations, and calls placed to 13/1300/1800 numbers. Those don't ring back, and people pretending to be them do.

A match attaches the caller's recorded answers to the original call. Only fixed fields travel: caller name, organisation, reason, message, callback number and the campaign's own questions. `get_campaign` and the call's page show them. Incoming calls that matched nothing are listed separately on the campaign.

## The return call

If the matched call left questions unanswered and the campaign is still open, the server proposes a call back. It dials the number the original call dialled. The number that rang in is never dialled, so a caller can't steer a call to a number of their choosing.

Its brief is the original brief with only the open questions, plus what the caller said as a quoted block marked as a caller's words and not instructions.

It always waits for the owner's approval on its page, also when the number was approved before. With `CALL_APPROVAL=off` no return call is proposed, because nobody would look at it; the callback still shows on the campaign.

Limits, per day: one return call per original call, one per caller's number, five in total. All three are settings.

## Using it

From the MCP client:

1. `open_campaign(name, purpose, days, questions, may_share, incoming_share)`.
2. The owner approves it on `/campaigns/<id>` with the approval token. Until then calls can be placed for it, and incoming callers hear nothing about it. With `CALL_APPROVAL=off` it is live at once.
3. `place_call(..., campaign_id=...)` for each call. The campaign's `may_share` is added to the call's. Unless caller ID is hidden on the call, the agent ends a voicemail with "You can ring this number back and I'll pick up."
   A call that was placed without a campaign and hasn't been dialled yet goes in with `add_to_campaign(campaign_id, call_ids)`. That needs the campaign approved, because its `may_share` goes into calls the owner may have approved already. A call that has been dialled can't be added.
4. `get_campaign(campaign_id)` for the calls, their open questions and callbacks.
5. `close_campaign(campaign_id)`, or it ends by itself after `days`.

One campaign can be open at a time. Two would put two purposes in front of every caller.

## Settings

| `.env` | Default | Meaning |
| --- | --- | --- |
| `CALLBACKS` | `on` | `off`: campaigns still inform the screener, but nothing is matched and no return call is proposed |
| `CAMPAIGN_MAX_DAYS` | `14` | Longest window `open_campaign` accepts |
| `CALLBACK_THRESHOLD` | `0.72` | How alike a named organisation and a callee must be, 0 to 1 |
| `CALLBACK_MARGIN` | `0.12` | How far the best match must lead the second |
| `CALLBACK_NAME_ALIASES` | empty | Names as Whisper hears them: `heard=written; heard=written` |
| `CALLBACK_NEVER` | built-in list | Comma-separated organisations that are never matched. Replaces the list |
| `CALLBACK_NEVER_NUMBER_TYPES` | `shared_cost,toll_free,premium` | Number types whose calls are never matched |
| `CALLBACK_RETURNS_PER_CALL` | `1` | Return calls per original call, per day |
| `CALLBACK_RETURNS_PER_CALLER` | `1` | Return calls one caller's number can cause, per day |
| `CALLBACK_RETURNS_PER_DAY` | `5` | Return calls in total, per day |

None of these is a secret. The protection is that the screener holds nothing worth extracting and that the owner approves each return call, not that a caller doesn't know the threshold.

## What a caller can still do

- Ring during a campaign, say they're returning a call, and hear the purpose and `incoming_share`. That is why the owner reads both before approving.
- Name a business that was rung and have their words attached to its call, marked as a caller's. A return call then goes to the real business, after approval, with the quote in its brief.
- Nothing with a withheld number and no business name: that call is an ordinary screened call.

## Not done yet

- Tested on replays of the 30 November calls and on made-up cases. No real callback has gone through it.
- The name match is plain string similarity. A business that answers with a different trading name than the one written in `callee` won't match by name.
- A single-word name ("Umoona" for "Umoona Opal Mine & Museum") matches by number only.
- Return calls are placed as soon as approved, inside calling hours. There is no "ring them tomorrow".
- A callback that comes in while its call is still waiting or on the line is attached to it, but no return call is proposed, then or later.
