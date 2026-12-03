# missed-call-textback

**When a contractor misses a call, the caller gets a text within seconds.** Emergencies are triaged with fixed safety rules, and routine jobs are booked into real open slots through [receptionist-mcp](https://github.com/LiNexusAi26/receptionist-mcp) over MCP, all without anyone picking up the phone.

![What it does](docs/explainer.gif)

*Animated overview of what it does. Full-resolution video: [docs/explainer.mp4](docs/explainer.mp4)*

```
(missed call from +14045550123)
  [SMS -> caller] Hi, this is Peachtree Comfort HVAC. Sorry we missed your call! What's going on? ...
  [caller] AC is blowing warm air upstairs
  [SMS -> caller] We can get a tech out: 1) Wed Dec 2 at 8 AM 2) Wed Dec 2 at 8:30 AM 3) Wed Dec 2 at 9 AM. Reply 1, 2 or 3 ...
  [caller] 2
  [SMS -> caller] Great, Wed Dec 2 at 8:30 AM. What name should we put it under?
  [caller] It's Dana Brooks
  [SMS -> caller] You're booked, Dana: AC / heating diagnostic visit on Wed Dec 2 at 8:30 AM. ...
  [SMS -> ON-CALL TECH] Booked by text: Dana Brooks +14045550123, Wed Dec 2 at 8:30 AM. Issue: 'AC is blowing warm air upstairs'

(missed call from +14045550177)
  [caller] I smell gas near the furnace
  [SMS -> caller] If you smell gas or a CO alarm is going off, or there's smoke or fire: leave the building now and call 911 ...
  [SMS -> ON-CALL TECH] LIFE-SAFETY call from +14045550177: 'I smell gas near the furnace'. Caller told to evacuate and call 911. Call them now.
```

## Why

Home-service businesses miss a large share of inbound calls because the owner is on a job, at lunch, or asleep. The caller doesn't leave a voicemail; they call the next company on the list. A text in the first minute keeps the job, but only if it does something useful: triage the problem, offer real times, and book.

## How it works

```
Twilio voice ─► /voice/incoming ─► ring the office for 20s
                       │ no answer / busy
                       ▼
               /voice/after-dial ─► text the caller ─► caller replies (/sms/inbound)
                                                            │
                         ┌──────────────────────────────────┼──────────────────────────┐
                   life-safety                           urgent                     routine
           (gas, CO, smoke, sparks)            (no heat + elderly, flooding)          │
           fixed evacuate/911 text               page on-call tech          check_availability ─► pick 1/2/3
           + page on-call tech                   + reassure caller          ─► name ─► book_appointment
                                                                                  (receptionist-mcp)
```

## Design decisions

- **A deterministic state machine, not a free-roaming agent.** A business phone line needs predictable behavior, so every state and transition is explicit and tested. Anything off-script (a custom time, a question, a complaint) hands off to a human instead of letting a model improvise. For teams that want the LLM version, [`prompts/sms-receptionist-agent.md`](prompts/sms-receptionist-agent.md) is a system prompt for running it as a Claude agent with the same MCP tools.
- **Safety can't be talked down.** Gas, CO, smoke and sparks are caught by keyword rules and get a fixed instruction text, not generated text. The optional Claude classifier only sees requests the rules didn't flag, and it can only *raise* urgency. The rules are tuned against false alarms too: "furnace won't fire up" is urgent, not a fire.
- **One calendar for voice and text.** Booking goes through receptionist-mcp over MCP (stdio or streamable HTTP), so the SMS flow, the voice agent and any other client share the same rules, slots, double-booking protection and caller history. Returning callers are greeted by name.
- **It degrades gracefully.** If the booking server is down or no slots are open, the caller still gets a human follow-up and the on-call phone gets an alert. A slot taken mid-conversation triggers a fresh offer.
- **Webhooks are verified** with Twilio request signatures. STOP is honored even if no conversation exists yet, and a second missed call never restarts a conversation already in progress.

## Run it

```bash
pip install -e . "receptionist-mcp @ git+https://github.com/LiNexusAi26/receptionist-mcp"
textback demo        # runs the three scenarios above against a real receptionist-mcp server
```

Production:

```bash
export TWILIO_ACCOUNT_SID=AC... TWILIO_AUTH_TOKEN=... TWILIO_FROM=+14045550100
export RING_NUMBER=+14045550111        # the phone that rings first (owner/office)
export ONCALL_PHONE=+14045550199       # who gets emergency and booking alerts
export BUSINESS_NAME="Peachtree Comfort HVAC" BUSINESS_PHONE="(404) 555-0100"
export RECEPTIONIST_MCP="receptionist-mcp --config business.json --db receptionist.db"   # or an https:// MCP URL
export PUBLIC_URL=https://textback.example.com
export ANTHROPIC_API_KEY=...           # optional: better service routing for vague requests
textback serve --port 8080
```

On your Twilio number, set **Voice → A call comes in** to `https://<host>/voice/incoming` and **Messaging → A message comes in** to `https://<host>/sms/inbound`.

## Prompts

- [`sms-receptionist-agent.md`](prompts/sms-receptionist-agent.md): system prompt for an LLM-driven version using receptionist-mcp tools.
- [`classify-service-request.md`](prompts/classify-service-request.md): the routing prompt used for vague, non-emergency requests.

## Part of a set

| Repo | Role |
|---|---|
| [receptionist-mcp](https://github.com/LiNexusAi26/receptionist-mcp) | MCP server: scheduling rules, calendar, caller history |
| **missed-call-textback** | Missed call to text conversation to booking |
| [estimate-followup-agent](https://github.com/LiNexusAi26/estimate-followup-agent) | Chases leads and unsold estimates by SMS |
| [mcp-guard](https://github.com/LiNexusAi26/mcp-guard) | Security scanner for the MCP servers above |

## Tests

19 tests cover triage (including false-alarm cases), the full booking flow, a slot taken mid-conversation, handoffs, STOP and duplicate-call handling, and the Twilio webhooks (including forged-signature rejection). An integration test books through a real receptionist-mcp server over MCP stdio and verifies the appointment lands in the shared calendar.

## License

MIT
