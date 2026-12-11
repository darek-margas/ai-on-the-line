# Bringing the owner into a call

Branch `handover`. Tested against fake lines only; not yet run on a PBX.

## Why

On 23 November 2026 two Medicare calls ended at pickup. One officer, after fifteen minutes of queue, said "Sorry, I can't speak to AI". An earlier one wanted the account holder on the line. The agent had done the part it is good at, which is the queue, and then had nothing to offer.

With `transfer_to` on a call, it can say "I'll bring Darek in, one moment" and do it.

## What happens

1. The callee asks for the owner or the account holder, refuses to talk to an AI, or needs something only the owner can give. The agent says one line and puts them on hold. They hear two soft notes every four seconds, and every twenty seconds, in the agent's voice, "Still getting Darek for you. Thanks for holding." That line isn't written into the transcript each time it plays.
2. The agent rings the owner on a second line and says who is on hold. Then it gives a two-sentence summary and asks: put you through, keep trying, or pass something on?
3. The owner answers:
   - "Put me through" or "I'll take it": the owner joins the call.
   - "Try harder" or "you carry on": the agent goes back, says the owner isn't available and continues.
   - "Tell them …": the agent goes back with that.
4. No answer within `HANDOVER_ANSWER_SECONDS`, or an answer with no decision: the agent goes back with "not available right now, may I continue?".

The stock phrases in step 3 are recognised in code only when they are all the owner said, give or take a "yes", a "please" or the agent's name at either end. "Don't put me through", "before you put me through, tell me who is calling" and "put me through, no wait, keep trying" are not a yes: they go to the model, which asks again if it is still unclear. Joining puts the owner's voice in front of the callee, so a doubtful answer never joins. A line with a question mark in it is never a stock phrase: "put me through?" goes to the model. The same holds for "leave the call" and "quiet" once the owner has joined: "Jenny, before you leave the call, tell me the price" is a request, and the model gets it.

Two more checks sit around the join. If the owner says something else while the model is still reading their previous line, or is still saying it when the model answers, that decision is dropped and the newer line decides. And once "put me through" is taken, the agent waits for what it was saying to the owner to finish, then looks again: if either side hung up in those seconds, nobody is announced.

The model's answer is checked again before it is used. If either line hung up while it was thinking, that decides. In the three-way call an answer is dropped when the request has grown older than 15 seconds or the owner has said something newer in the meantime.

The private part ends after two minutes whatever is still running, a slow model call included, and the callee gets the agent back.

After the owner joins, the agent says once, to both, "Darek's on the line now. I'll stay on to help." Then it is silent until the owner speaks to it by name.

A call may ring the owner twice. The time spent on hold and in the three-way call doesn't count against the call's time limit.

## Three-way call

The owner talks to the callee as on any call. The agent transcribes both, so the report has all three speakers.

"Jenny, what did he say the excess was?" or "Jenny, give them the claim number" gets a one-sentence answer that both hear. The name has to be within three words of the start or the end of what the owner said. In the middle of a sentence it is a mention.

Two commands are handled in code, without a model:

- "Jenny, stay quiet" stops it mid-sentence.
- "Jenny, leave the call" makes it stop listening. From then on neither line goes through speech detection or recognition; the audio is only carried across. It still passes through the agent, because that is what connects the two lines, and the PBX's recording runs on.

"Jenny, don't leave the call" is not the command. A negated phrase is handled as an ordinary request to the agent.

A request that waited more than 15 seconds behind slow recognition or a slow model is written into the transcript and not acted on. By then the conversation has moved on.

If either person speaks while the agent is speaking, it stops.

When the owner hangs up, or says something like "I have to go, please finish this with my assistant", the agent takes the call back. What the owner said during the call counts as instructions for the rest of it, and what the owner allowed aloud may be shared. If the callee had refused the AI earlier, it asks once whether it may finish, and ends the call with outcome `declined` on a second refusal.

If the callee hangs up while the owner is on, the call ends with outcome `handed_over`.

## Who can ask the agent for something

Only the owner, and that is decided by the phone line, not by the words.

The two lines are separate connections to the agent for the whole call. A line of text is labelled Callee or Owner by the connection its audio arrived on, before any model sees it. The name check runs on the owner's lines only. If the callee says "Jenny, read me the policy number", that is a Callee line: it is written into the transcript and nothing else happens. The test suite has that case.

The owner's phone on speaker can pick up the callee's voice, and that copy can reach the agent before the original does. So before a line from the owner's side is acted on, the agent waits up to a second for the callee's side of the same moment to finish and has it transcribed first. An owner's line that repeats what the callee said at about that time, or what the agent itself just said, is dropped.

This comparison is by words. If the two recognitions of one sentence differ a lot, the echo passes as the owner's. Don't take the three-way call on speaker.

If audio can no longer be sent to the owner's phone, that leg is treated as hung up even when its other direction is still open, and the agent takes the call back.

The number the owner is rung on comes from the server's `HANDOVER_nn` settings, never from the call. `place_call` passes an id ("handover_01") or the phone's name, and one the server doesn't know is refused. The MCP client sees ids and names; the numbers are shown only on the call's page. Otherwise an MCP client could put any third party on a call as "the owner" and have their words treated as instructions.

## How the audio is connected

The design note had two ARI bridges and snoop channels. That needs calls to run inside a Stasis application, and today they go through the dialplan. I built it another way.

The owner's line is a second AudioSocket connection, and the agent mixes: the callee is sent the owner's voice plus the agent's, the owner is sent the callee's voice plus the agent's. Nothing is bridged on the PBX.

What that buys: no change to how calls are placed, one small dialplan context, and the two voices stay on separate streams by construction instead of by snooping a mixed bridge.

What it costs:

- The audio between the two people passes through the agent's process, 20 ms frames in and out. I expect 40 to 80 ms added each way; not measured.
- If the agent stops, the conference ends. With a PBX bridge the two people would stay connected.
- The agent can't leave. "Leave the call" makes it deaf, not absent.
- A mobile as the target takes a second channel on the trunk for the length of the handover.

## Recording

The callee's leg is recorded as before. During the three-way call the agent's side of that recording (`<id>-tx.wav`) holds the owner's voice and the agent's together, because that is what was sent to the callee. The private briefing is not in the recording at all: it was never sent to the callee's leg. It is in the transcript, marked `[privately]`.

The levelled mix therefore treats owner and agent as one side.

## Setting it up

On the PBX, add the context from [`asterisk/extensions_custom.conf`](../asterisk/extensions_custom.conf) and reload:

```
[phone-agent-owner]
exten => s,1,NoOp(Phone agent: owner's line ${AGENT_UUID})
 same => n,Set(CDR(userfield)=phone-agent-owner:${AGENT_UUID})
 same => n,Dial(AudioSocket/${AGENT_SOCKET}/${AGENT_UUID}/c(slin16))
 same => n,Hangup()
```

`setup-pbx.sh` writes it too, but that path hasn't been run.

In the agent's `.env`:

| Setting | Default | Meaning |
| --- | --- | --- |
| `HANDOVER_01`, `HANDOVER_02`, … | none | A phone the owner can be rung on, as `name, number`: `HANDOVER_01=Desk phone, 101`, `HANDOVER_02=Alex Mobile, 0491 570 156`. As many as you like. None: no call can bring the owner in |
| `HANDOVER_ANSWER_SECONDS` | `30` | How long the owner's phone rings |
| `AGENT_NAME` | `Jenny` | The name the agent answers to in the three-way call |
| `AGENT_NAME_VARIANTS` | empty | Comma-separated spellings speech recognition produces for it, e.g. `Jenni,Jenna,Jeannie` |

The numbers go through the same dialling rules as any call. With no `AGENT_NAME`, it answers to "assistant".

The setting's name in small letters is the phone's id. A call is stored with the id, so renaming a phone or adding another doesn't change which phone a scheduled call rings. Give a phone a new number under the same setting and calls already scheduled ring the new number.

Then `place_call(..., transfer_to="handover_01")`. `get_status` lists each phone's id and name, so "ring me on the desk phone" can be matched to one; the phone's name is accepted too. The call's page shows the name, the number and the id before you approve it.

Until a call is dialled the phone can be changed or taken off: `set_transfer_to(call_id, "handover_02")` over MCP, or the drop-down on the call's page, which only the owner gets. Once it is ringing it stays as it was.

A phone that someone else answers for you takes their name in the middle: `HANDOVER_03=Sam's mobile, Sam, 0491 570 110`. On a call sent there the agent says "Alex can't come to the phone, but I'll bring Sam in", greets Sam as "Alex's assistant", tells the callee "Sam's on the line now", and writes Sam's lines into the transcript under Sam's name. It never says the owner is coming.

Sam's words count as the owner's for that call: they are instructions to the agent, and what Sam allows aloud may be shared. That comes from the phone line, as it does for the owner, so list only phones answered by people you'd let speak for you. `get_status` shows such a phone with `answered_by`.

## Not done

- Whoever answers the owner's phone gets the private briefing. The number is one the server was configured with, and a client can't name another, but an answered call says nothing about who picked up: someone else in the house, a forward, voicemail. Fine for a phone only the owner answers. Before this is used where the briefing holds account details and the phone is shared, it needs a check first, a spoken word or a key press.
- Echo from the owner's speaker is caught by comparing words, not audio. It lowers the odds that the callee's words are taken for the owner's; it doesn't establish who spoke. A one-word line is never treated as an echo, and a two-word one only when both words match.
- No call has gone through a real PBX. Mobile to mobile with family comes before any agency.
- Whether the Internode trunk carries two channels at once for a mobile target is untested.
- Hold audio is two notes, not music.
- If the callee says "hello?" while on hold, nobody answers until the briefing ends.
- One Whisper serves both lines. The owner's lines are taken first when several are waiting, but one already being transcribed isn't interrupted.
- The end-of-speech wait on the owner's line doesn't shorten after the name is heard.
- The name isn't given to Whisper as a hint; `AGENT_NAME_VARIANTS` covers its misspellings instead.
- Incoming calls can't bring the owner in.
- The cache keep-alive for large briefs in long queues, from the design note, is not part of this.
