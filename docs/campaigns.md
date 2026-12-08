# Campaigns and callbacks

A campaign is a set of calls for one purpose, open for a few days. While it is open, the assistant that answers incoming calls knows that purpose, so a business ringing back gets asked the questions instead of being told "I'll pass on a message".

## The problem

On 30 November 2026 the agent rang seven places about one night's accommodation. Two rang back. The motel rang from a mobile, the visitor centre from the number that had been dialled. Both reached the screener, which knew nothing about the calls, took a message, and the answers arrived a day late through me. The visitor centre hung up during the nine-second greeting.

Small businesses ring back. They miss a call at the desk, see the number, and return it an hour later from whatever phone is nearest. An agent that places calls and can't take the reply loses the people most willing to answer.

## The idea, and the part I didn't build

The obvious fix is to let the screener look up the earlier call: who was rung, what was asked, what they said. I didn't build that. The screener talks to whoever rings, and anything it can read, a caller can talk it into saying.

So the work is split in two.

The model on the phone is given one sentence of purpose, a few questions and a short list of facts it may share. All of it is written to be heard by a stranger. It asks the questions and records the answers.

Everything that needs the call history happens in code after the caller has hung up: working out which call the callback belongs to, attaching the answers, and proposing a call back if questions are still open. No model reads the caller's words to make those decisions, and the caller is no longer on the line to argue with the result.

## One callback, start to finish

The example is the 30 November case as it would run now.

1. The MCP client opens a campaign: purpose "a room in Hay for a family of five on the night of 18 January", two questions (is a room free, price per night), and `incoming_share` of "it is for one night".
2. The owner reads those on the campaign's page and approves it.
3. The client places seven calls with the campaign's id. The motel doesn't answer. The agent leaves a voicemail ending "You can ring this number back until Thursday 3 December and I'll pick up." At the visitor centre the person who knows the prices is out, and the agent offers the same thing aloud.
4. An hour later someone rings from a mobile. The screener answers with the short greeting. The caller says they're from the Nicholas Royal Motel returning a call about a room.
5. The screener says what the enquiry is about, asks the two questions, and takes the answers. Asked which dates exactly, or who else was rung, it says it doesn't have other details in front of it.
6. The caller hangs up. The server compares the mobile number with the numbers dialled: no match. It compares "Nicholas Royal Motel" with the seven callee names: one clear match.
7. The answers are attached to the motel's original call. `get_campaign` and the call's page now show them, marked as a caller's words.
8. The original call was a voicemail, so its own questions are all still open. The server proposes a call back to the motel's own number, with those questions and the caller's words quoted in the brief. It waits on its page for the owner, who rejects it if the callback already said enough.

```mermaid
sequenceDiagram
    participant C as MCP client
    participant S as Server
    participant O as Owner
    participant M as In-call model
    participant B as Business

    C->>S: open_campaign(purpose, questions, shares)
    O->>S: approve on /campaigns/<id>
    C->>S: place_call(campaign_id)
    S->>B: call (voicemail, or questions left open)
    B->>M: rings back, from any phone
    Note over M: knows the purpose, the questions<br/>and incoming_share. No call history.
    M->>S: caller's name, business, answers
    Note over S: after hang-up, in code:<br/>match by number, then by name
    S->>C: get_campaign shows the callback on its call
    S-->>O: return call proposed, if questions are open
    O-->>S: approve
    S-->>B: dials the number dialled before
```

## What the in-call model knows

With a campaign open and approved, the screener's brief gains:

- the purpose, one sentence written to be said aloud;
- the campaign's questions for someone returning a call;
- `incoming_share`, a short list of facts it may give a caller.

It gets no list of who was rung, no call's brief, answers or transcript, and no tool to fetch one. It is told to say it doesn't have other details in front of it, and never to confirm or deny that a particular business was rung.

A caller who can't talk now is asked when and on which number the assistant should ring back. It asks for itself, because the return call is its own to place; in the second [test callback](stories/ringing-back.md) it asked on my behalf, and only after the caller had offered. It doesn't promise the time: the return call still waits for approval.

The greeting is shortened to "Hi, {owner}'s assistant speaking. How can I help?" while a campaign is live.

The same brief goes to every caller. There is no "share more once the caller is identified", because the model has nothing to identify a caller against. If a fact should only reach a business that was actually rung, put it in `may_share`, which is used on calls the agent places, and leave it out of `incoming_share`.

## Which call a callback belongs to

The matching is in [`phone_agent/campaigns.py`](../phone_agent/campaigns.py).

Only calls that were actually dialled are considered, and only those first dialled before the incoming call arrived. A call still waiting for its time or for approval can't be what someone is ringing back about, so it is never matched. Matching runs after the caller has hung up, and by then another call may have gone out; it isn't a candidate either. Where a place was rung more than once, the callback goes to the call dialled last before the caller rang. A retry that went out after they rang doesn't count.

1. If the caller's number is one the campaign dialled, that call is the match.
2. If it is a number one of the campaign's calls was forwarded to, that call is. This only works where the signalling named the number: a forward the PBX followed, a target the carrier gave, or the number it asserted for whoever answered. Nothing has matched this way on a real call yet. If calls to several different places were forwarded to that one number (an answering service that takes calls for three hire firms), the number doesn't say which: the name the caller gave has to pick one of them by the rule in step 3, or the callback stays unmatched.
3. Otherwise the organisation the caller named is compared with each callee's name. It must score at least `CALLBACK_THRESHOLD` and lead the next-best place by `CALLBACK_MARGIN`. Two places that sound alike give no match.

One word is not enough for a name match unless it is the callee's whole name: "a motel" matched the only motel in the campaign until a test caught it.

Never matched: a caller naming a bank, a tax office, a telco or anything else on the `CALLBACK_NEVER` list, calls placed to such organisations, and calls placed to 13/1300/1800 numbers. Those don't ring back, and people pretending to be them do.

A match attaches the caller's recorded answers to the original call. The call's page and the campaign's page say how each callback was matched; a match by name is marked as not verified. Only fixed fields travel: caller name, organisation, reason, message, callback number and the campaign's own questions. Incoming calls that matched nothing are listed separately on the campaign, so a callback from a business whose name didn't match is still there to read.

## The return call

If the matched call left questions unanswered and the campaign is still open, the server proposes a call back. A question counts as answered if the call itself got an answer, or if a callback from the number that was rung answered a campaign question of the same name. A caller who was matched only by the business they named closes nothing. Their answer is kept and shown, the question stays open and is marked "answered by an unverified caller" on the campaign page (`answered_unverified` in `get_campaign`), and the return call asks it again. A number can be faked too, so "from the number" is a stronger match and not proof. It dials the number the original call dialled. The number that rang in is never dialled, so a caller can't steer a call to a number of their choosing.

Its brief is the original brief with only the open questions. What the caller said is not put into the brief's context. It travels in a field of its own, `caller_said`, and the model on the return call sees it in a separate section headed as a caller's words that nobody has checked. Each item is flattened to one line with its quote marks and `#` removed, so nothing a caller says can look like another part of the brief. The approval page shows it the same way, apart from the context.

It always waits for the owner's approval on its page, also when the number was approved before. With `CALL_APPROVAL=off` no return call is proposed, because nobody would look at it; the callback still shows on the campaign.

Limits, per day: one return call per original call, one per caller's number, five in total. All three are settings.

## Using it

From the MCP client:

1. `open_campaign(name, purpose, days, questions, may_share, incoming_share)`.
2. The owner approves it on `/campaigns/<id>` with the approval token. The client can't approve it. Until then calls can be placed for it, and incoming callers hear nothing about it. With `CALL_APPROVAL=off` it is live at once.
3. `place_call(..., campaign_id=...)` for each call. The campaign's `may_share` is added to the call's, and unless caller ID is hidden on the call, the agent may offer a ring-back (below).
4. `get_campaign(campaign_id)` for the calls, their open questions and callbacks.
5. `close_campaign(campaign_id)`, or it ends by itself after `days`.

One campaign can be open at a time. Two would put two purposes in front of every caller.

### Moving the end

`set_campaign_end(campaign_id, days)` sets the end to `days` from now. That can be later than it was, when a supplier says they'll ring on Friday and the campaign ends on Thursday, or earlier. A campaign that ran out by itself opens again the same way, as long as no other campaign has been opened since. Its approval stays: what a caller may hear hasn't changed.

The client can move the end to at most `CAMPAIGN_MAX_DAYS` after the day the campaign was opened. That is the longest window the owner could have approved, so a client can't keep a campaign alive by extending it every week. The owner, on the campaign's page, can go `CAMPAIGN_MAX_DAYS` from today.

`close_campaign` ends it at once and for good. A closed campaign can't be opened again; open a new one, which the owner approves like the first.

Calls of the campaign that haven't been dialled follow both changes. After a new end they tell the callee the new date. After a close they still go out, without the offer to ring back, because nobody answering would know what the call was about.

### "Call me back on this number"

A person doing this research by phone says it all the time: "That's fine. Could you check with your fleet manager and call me back on this number when you know?" Outside a campaign the agent can't say it, because whoever answered the return call would know nothing about the first one.

On a call placed for a campaign it can. It is a fallback. The call is there to get the answers from the person on the line, and an agent that offers a ring-back early has found a polite way to stop asking. The first voicemail-only version of this said nothing about order, so the instruction now does.

The server adds it to the call's context:

- the aim is the answers, on this call. Ask every question first and take what they can say now: a rough figure or a range is worth more than a promise to ring;
- if they'd have to check, ask whether they can look it up while the agent waits, or whether the person who knows is there;
- only for what is still open after that, offer it, once. Never as an opening, never to end a call sooner, and not when everything has been answered;
- say it is this same number, the one the call comes from, and give no other. With `CALLBACK_NUMBER` set the agent knows the digits, reads them out if asked, and puts them in a voicemail. The number is spoken digit by digit: Piper reads "5550" as five thousand five hundred and fifty, and Whisper heard "02" back as "0 to";
- say the owner's assistant will pick up, and that they only need to say which business they are from and that they are returning the call. The business name is what the match is made on when they ring from another phone;
- say until when: the hour the campaign closes, rounded down, as "1 pm on Saturday 12 December". A campaign that closes before nine in the morning is announced as ending the day before, without an hour;
- a voicemail message ends with the same offer in one sentence.

A call with caller ID hidden doesn't get the instruction: nobody can ring back a number they can't see. A call outside a campaign never gets it.

The text is the server's, not the client's, so it reads the same on every call and the date is always the campaign's own.

The agent can't find out its own number. What a callee's phone shows is decided by the phone provider, not by what the PBX sends, so neither `CALLER_ID` nor ARI is a reliable source. `CALLBACK_NUMBER` is where you write the number as people see it, in any form: `02 5550 0199`, `+61 2 5550 0199` or `0255500199` are the same number. Without it the agent says "this number" and relies on the callee's phone having shown it, and a voicemail carries no digits, which is weaker: the person listening later may not have the call log in front of them.

The agent tells callees the national form. Whatever form ends up in a sentence, national, international with or without the `+`, run together, in brackets, or without its area code when `DIAL_LOCAL_AREA_CODE` is set, it is recognised as that number and read out in the groups the country's numbering plan gives it: "zero two, five five five zero, zero one nine nine", or "plus six one, two, …" when it was written internationally. The grouping comes from the `phonenumbers` library and `DIAL_COUNTRY`, not from where you put the spaces. Other numbers in a sentence are left as they are.

### Where the ring-back lands

The offer says "ring this number and I'll pick up". Whether that is true depends on the PBX, not on the agent.

My inbound route rang the desk phone for 25 seconds before it passed an unknown caller to the assistant. On 7 December 2026 a hire firm returned a voicemail from the number that had been dialled. The desk phone rang for four seconds, they hung up, and later wrote that they had taken the calls for a scam.

The dialplan now asks the agent first: `POST /expected` with the caller's number returns "yes" when the live campaign has dialled that number, or a call of it was forwarded to it, and "no" otherwise. On "yes" the call goes to the assistant at once, at night too. The steps are in [the Asterisk guide](asterisk-freepbx.md#8-calls-forwarded-from-a-mobile).

Only the number counts, because nobody has spoken yet. Someone ringing back from another phone still waits behind the desk phone, and is matched by name afterwards as before. The question needs the same token as `/inbound`, and the answer tells the PBX nothing about the call that was placed.

### Writing the three public fields

`purpose`, `questions` and `incoming_share` are what a stranger can get out of the screener. Write them that way.

The purpose is one sentence that makes sense said aloud after "it's about": "a room in Hay for a family of five on the night of 18 January". No surname, home suburb or budget.

Keep the questions few and answerable by any of the businesses rung: availability, total price, what the price covers, who to ask for. The detailed questions for one supplier belong in that call's own brief. A campaign opened with thirty questions makes every callback a thirty-question interview.

`incoming_share` is for what a returning caller needs in order to answer: party size, the dates. It should be shorter than `may_share`.

### Calls placed before the campaign

Calls that were scheduled without a campaign go in with `add_to_campaign(campaign_id, call_ids)`, as long as they haven't been dialled. Each then counts as placed for the campaign and gets its `may_share`.

That needs the campaign approved first, because the share list goes into calls the owner may have approved already. Adding a call that is already in the campaign changes nothing except to bring its ring-back instruction up to date, for instance after the campaign's dates changed. A call that has been dialled can't be added, and neither can an incoming call or a return call. To have a finished call in a campaign, place it again with `campaign_id`.

### A client that doesn't see the tools

The campaign tools appear when the server is upgraded. A client that stored the tool list when it was connected keeps the old one. ChatGPT did: after the upgrade it still listed five tools until the connector was refreshed in its settings and a new conversation started.

## What the owner sees

`/campaigns` lists campaigns; `/campaigns/<id>` shows one. Opened with the approval token, the page has the Approve and Close buttons and a date field, "Open until", that moves the end. The time is in the server's timezone, like every time on these pages. Opened with the ordinary token it shows the same content with "Waiting for your approval" and none of the controls.

The page shows the purpose, questions and both share lists as they will be used, then each call with its open questions and any callbacks attached to it, then incoming calls that matched nothing.

A proposed return call appears like any other call waiting for approval, with the caller's words quoted in its brief.

## Settings

| `.env` | Default | Meaning |
| --- | --- | --- |
| `CALLBACKS` | `on` | `off`: campaigns still inform the screener, but nothing is matched and no return call is proposed |
| `CALLBACK_NUMBER` | empty | Your number as a callee's phone shows it, national or international, e.g. `02 5550 0199`. Used when the agent offers a ring-back. Empty: it says "this number" |
| `CAMPAIGN_MAX_DAYS` | `14` | Longest window `open_campaign` accepts |
| `CALLBACK_THRESHOLD` | `0.72` | How alike a named organisation and a callee must be, 0 to 1 |
| `CALLBACK_MARGIN` | `0.12` | How far the best match must lead the second |
| `CALLBACK_NAME_ALIASES` | empty | Names as Whisper hears them: `heard=written; heard=written` |
| `CALLBACK_NEVER` | built-in list | Comma-separated organisations that are never matched. Replaces the list; `none` switches it off |
| `CALLBACK_NEVER_NUMBER_TYPES` | `shared_cost,toll_free,premium` | Number types whose calls are never matched |
| `CALLBACK_RETURNS_PER_CALL` | `1` | Return calls per original call, per day |
| `CALLBACK_RETURNS_PER_CALLER` | `1` | Return calls one caller's number can cause, per day |
| `CALLBACK_RETURNS_PER_DAY` | `5` | Return calls in total, per day |

None of these is a secret. The protection is that the screener holds nothing worth extracting and that the owner approves each return call, not that a caller doesn't know the threshold.

## What a caller can still do

- Ring during a campaign, say they're returning a call, and hear the purpose and `incoming_share`. That is why the owner reads both before approving.
- Name a business that was rung and have their words attached to its call, marked as a caller's. A return call then goes to the real business, after approval, with the quote in its brief.
- Nothing with a withheld number and no business name: that call is an ordinary screened call.

Problems that are known and not fixed are in [known problems](known-problems.md#campaigns-and-callbacks).

## Not done yet

- Tested on replays of the 30 November calls and on made-up cases. The first real campaign was opened on 5 December 2026 with five scheduled calls added to it. On 7 December I rang in from an internal extension as one of the businesses, after its call had gone out: the call was matched by name (Whisper heard the last word of the name as a different word that sounds the same; score 0.75), the answers were attached and a return call waited for approval. Both test calls are written up in [Ringing back](stories/ringing-back.md), with the firm's name replaced by an invented one: they were staged, and no business said any of it. No callback from a business has gone through it yet.
- The name match is plain string similarity. A business that answers with a different trading name than the one written in `callee` won't match by name.
- A single-word name ("Umoona" for "Umoona Opal Mine & Museum") matches by number only.
- Return calls are placed as soon as approved, inside calling hours. There is no "ring them tomorrow".
- A callback that comes in while its call is still on the line is attached to it, but no return call is proposed, then or later.
- A call that has already been dialled can't be moved into a campaign.
- Whether a callback answered a call's open question is decided by name only. A campaign question called `price` closes the call's question `price`; `total_price` closes nothing, and the return call still asks. Give both the same name when you open the campaign. Whatever the screener wrote under that name counts as the answer, also "I'd have to check". The same name is taken to mean the same question: if the call asks `price` for the total and the campaign asks `price` per person, the wrong figure closes it.
- Deleting an incoming call removes what was copied from it to the call it returned, and the questions it closed are open again. A return call already proposed from it stays, with the caller's words in its brief, until it is rejected or deleted itself.
- Handling one incoming call twice attaches it once and proposes one return call. Nothing replays calls today; this is there for when something does.
