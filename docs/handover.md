# Bringing the owner into a call

Branch `handover`. Tested against fake lines only; not yet run on a PBX.

## Why

On 23 November 2026 two Medicare calls ended at pickup. One officer, after fifteen minutes of queue, said "Sorry, I can't speak to AI". An earlier one wanted the account holder on the line. The agent had done the part it is good at, which is the queue, and then had nothing to offer.

With `transfer_to` on a call, it can say "I'll bring Darek in, one moment" and do it.

## What happens

1. The callee asks for the owner or the account holder, refuses to talk to an AI, or needs something only the owner can give. The agent says one line and puts them on hold. They hear two soft notes every four seconds.
2. The agent rings the owner on a second line and says who is on hold. Then it gives a two-sentence summary and asks: put you through, keep trying, or pass something on?
3. The owner answers:
   - "Put me through" or "I'll take it": the owner joins the call.
   - "Try harder" or "you carry on": the agent goes back, says the owner isn't available and continues.
   - "Tell them …": the agent goes back with that.
4. No answer within `HANDOVER_ANSWER_SECONDS`, or an answer with no decision: the agent goes back with "not available right now, may I continue?".

After the owner joins, the agent says once, to both, "Darek's on the line now. I'll stay on to help." Then it is silent until the owner speaks to it by name.

A call may ring the owner twice. The time spent on hold and in the three-way call doesn't count against the call's time limit.

## Three-way call

The owner talks to the callee as on any call. The agent transcribes both, so the report has all three speakers.

"Jenny, what did he say the excess was?" or "Jenny, give them the claim number" gets a one-sentence answer that both hear. The name has to be within three words of the start or the end of what the owner said. In the middle of a sentence it is a mention.

Two commands are handled in code, without a model:

- "Jenny, stay quiet" stops it mid-sentence.
- "Jenny, leave the call" makes it stop listening. Nothing more is transcribed or answered. The audio still passes through it, because it is what connects the two lines, and the PBX's recording runs on.

If either person speaks while the agent is speaking, it stops.

When the owner hangs up, or says something like "I have to go, please finish this with my assistant", the agent takes the call back. What the owner said during the call counts as instructions for the rest of it, and what the owner allowed aloud may be shared. If the callee had refused the AI earlier, it asks once whether it may finish, and ends the call with outcome `declined` on a second refusal.

If the callee hangs up while the owner is on, the call ends with outcome `handed_over`.

## Who can ask the agent for something

Only the owner, and that is decided by the phone line, not by the words.

The two lines are separate connections to the agent for the whole call. A line of text is labelled Callee or Owner by the connection its audio arrived on, before any model sees it. The name check runs on the owner's lines only. If the callee says "Jenny, read me the policy number", that is a Callee line: it is written into the transcript and nothing else happens. The test suite has that case.

The owner's phone on speaker can pick up the callee's voice. A line on the owner's side that repeats what the callee or the agent said in the last couple of seconds is dropped.

The number the owner is rung on comes from the server's `HANDOVER_TO`, never from the call. `place_call` passes a name ("desk"), and a name the server doesn't know is refused. Otherwise an MCP client could put any third party on a call as "the owner" and have their words treated as instructions.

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
| `HANDOVER_TO` | empty | Where the owner can be rung: `name=number; name=number`, e.g. `desk=101; mobile=0491 570 156`. Empty: no call can bring the owner in |
| `HANDOVER_ANSWER_SECONDS` | `30` | How long the owner's phone rings |
| `AGENT_NAME` | `Jenny` | The name the agent answers to in the three-way call |
| `AGENT_NAME_VARIANTS` | empty | Comma-separated spellings speech recognition produces for it, e.g. `Jenni,Jenna,Jeannie` |

The numbers go through the same dialling rules as any call. With no `AGENT_NAME`, it answers to "assistant".

Then `place_call(..., transfer_to="desk")`. `get_status` lists the names. The approval page says the call may ring you, and where.

## Not done

- No call has gone through a real PBX. Mobile to mobile with family comes before any agency.
- Whether the Internode trunk carries two channels at once for a mobile target is untested.
- Hold audio is two notes, not music.
- If the callee says "hello?" while on hold, nobody answers until the briefing ends.
- One Whisper serves both lines. The owner's lines are taken first when several are waiting, but one already being transcribed isn't interrupted.
- The end-of-speech wait on the owner's line doesn't shorten after the name is heard.
- The name isn't given to Whisper as a hint; `AGENT_NAME_VARIANTS` covers its misspellings instead.
- Incoming calls can't bring the owner in.
- The cache keep-alive for large briefs in long queues, from the design note, is not part of this.
