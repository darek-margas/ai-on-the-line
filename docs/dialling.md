# Which numbers it dials

The agent checks every number before it queues a call, whatever the PBX's outbound routes would allow. The rules are settings in `.env`, and numbers are checked against Google's libphonenumber data, so they work for any country.

Out of the box it's set up for Australia: mobiles, landlines with an area code, free-call numbers and internal extensions. It refuses 13/1300 numbers, premium numbers, international numbers and anything it can't recognise.

Emergency numbers are refused in every configuration. That covers the emergency numbers libphonenumber knows for your country plus 000, 106, 110, 111, 112, 119, 911, 999 and 0118, checked before any other rule, including your own patterns. An AI calling an emergency line by mistake costs someone else time.

The same goes for a number that would still reach one. On a PBX that takes 0 or 9 for an outside line, `0000` and `9000` are 000 in Australia, `9997` is 997 in Poland and `915` is 15 in France, so an emergency number of your country with a 0 or 9 in front is refused too. If your PBX really has such an extension, list it in `DIAL_ALLOW_PATTERN`.

| Setting | Default | What it does |
| --- | --- | --- |
| `DIAL_COUNTRY` | `AU` | Your country, as a two-letter code. Numbers without a `+` are read as numbers in this country. |
| `DIAL_ALLOW` | `fixed_line,mobile,toll_free` | Number types to allow. Also available: `shared_cost` (Australian 13/1300), `premium`, `voip`, `personal`, `uan`. |
| `DIAL_INTERNATIONAL` | `false` | Allow numbers in other countries (still limited to the types above). A country that shares your calling code counts as another country: Kazakhstan from Russia, Jersey from the UK, Jamaica from the US. |
| `DIAL_LOCAL_AREA_CODE` | empty | Accept numbers without an area code, e.g. `02` for Sydney. They're checked with it and dialled as given. Blocking and remembered approvals go by the full number, so `5550 1234` and `02 5550 1234` are the same destination. |
| `DIAL_EXTENSIONS` | `[1-9]\d{1,4}` | Internal extensions (regex), dialled as given. Empty to allow none. A public short number that fits the pattern (1223 in Australia, 101 in the UK, 988 in the US) is not treated as an extension. |
| `DIAL_ALLOW_PATTERN` | empty | Extra numbers to allow (regex on the digits), e.g. a short code your PBX handles. |
| `DIAL_BLOCK_PATTERN` | empty | Numbers to refuse even if the rules above allow them. Matched against the number however it was written: `0491570156` also blocks `+61 491 570 156`, and `0255501234` blocks `5550 1234` typed without its area code. |
| `DIAL_FORMAT` | `national` | What the PBX gets: `national` (`0491570156`, international as `0011…` from Australia) or `e164` (`+61491570156`). |

Patterns match the whole number, digits only (a leading `+` is dropped before matching).

Some examples:

```sh
# Sydney, including 8-digit local numbers
DIAL_LOCAL_AREA_CODE=02

# UK, mobiles and landlines only, trunk wants +44...
DIAL_COUNTRY=GB
DIAL_ALLOW=mobile,fixed_line
DIAL_FORMAT=e164

# Also allow Australian 13/1300 numbers, but never one particular number
DIAL_ALLOW=fixed_line,mobile,toll_free,shared_cost
DIAL_BLOCK_PATTERN=1300123456
```

When a number is refused, `place_call` fails straight away with the reason, so Claude can tell you instead of queueing a call that would fail later.

Calling hours (`CALL_HOURS`) apply to outside numbers only; extensions can be called at any time. Write them as `08:30-18:30`; the agent won't start with hours it can't read.

---

Part of [AI on the Line](https://github.com/darek-margas/ai-on-the-line) by Darek Margas. This page is licensed under [CC BY-SA 4.0](LICENSE.md).

## Hiding your number

A call centre's phone system logs the number that rang. `place_call` takes `hide_number`: true withholds your caller ID on that call, false shows it. When a call doesn't say, numbers of the types in `DIAL_HIDE_NUMBER_FOR` are hidden and everything else is shown. The default is `shared_cost`, which in Australia is 13 and 1300 numbers; add `toll_free` for 1800. A motel or a tradesperson still sees who rang and can call back, which a hidden number rules out.

The approval page says when a call goes out hidden.

Nothing is hidden until the server knows how to ask the PBX for it. There are two ways.

### A context on the PBX (SIP privacy)

```
DIAL_HIDE_NUMBER_ENDPOINT=Local/{number}@phone-agent-hidden/n
```

Hidden calls go to this endpoint instead of `DIAL_ENDPOINT`. The context marks the caller ID as private and then dials as usual. On FreePBX, in `extensions_custom.conf`:

```
[phone-agent-hidden]
exten => _X.,1,Set(__CALLINGNAMEPRES_SV=prohib_not_screened)
same => n,Set(__CALLINGNUMPRES_SV=prohib_not_screened)
same => n,Goto(from-internal,${EXTEN},1)
```

FreePBX restores those two variables at the start of its outbound caller ID step. Its `TIOHIDE` variable looks like the obvious switch, but the same step sets it back to "no" one line before testing it.

The trunk has to pass the request on. For a PJSIP trunk that means `trust_id_outbound=yes` together with `send_pai` (or `send_rpid`). Asterisk then sends `Privacy: id` with your number in `P-Asserted-Identity`, and the provider withholds it from the person you call. With `trust_id_outbound=no` it sends neither header, and the fixed `from_user` most trunks have keeps showing the number.

Whether a provider honours `Privacy: id` has to be tried: call a mobile and look. Internode in Australia does.

### A dial prefix

```
DIAL_HIDE_NUMBER_PREFIX=1831
```

Used when no hidden endpoint is set. The prefix is dialled in front of the number: 1831 in Australia (1832 presents the number), `*67` in North America, 141 in the UK. The outbound route needs a pattern that matches the prefix followed by the number and sends both to the trunk; without one the call fails at once. On FreePBX `*31` is already a feature code, so use the digit form.

The prefix is not part of the number: the dialling rules, the block list and remembered approvals all see the number without it.
