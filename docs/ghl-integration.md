# BlackSync × GoHighLevel: two-way integration

Status as of Dec 22, 2026.

This page lists what already worked, what was built for this rollout, how it was tested, and what we still need from you before anything goes live. It contains no keys or credentials.

---

## 1. Summary

| Area | Status |
|---|---|
| Connect GoHighLevel (private integration token + location ID, or OAuth) | Already worked |
| Contacts, notes, outcome tags, pipeline stage moves, do-not-disturb (DND) on opt-out | Already worked |
| **GHL calendar used live on calls**: availability, book, confirm, reschedule, cancel | **New**, tested against a simulated GHL |
| **Call triggers from GHL workflows** (new lead, callback, confirmation, reminder, no-show, reactivation, tag added, stage changed) | **New**, tested |
| **After-call sync**: transcript note, tags, callback task, custom fields, automatic retries | **New**, tested |
| **Radar plays from GHL**: missed appointment, callback due, overdue follow-up, interested with no appointment | **New**, tested |
| **Public API and MCP**: availability, appointments, triggers | **New**, tested |
| **Your own Mistral API key**, with an explicit fallback model | **New**, tested |
| **Admin switch for API/MCP access** (per account, audited) | **New**, tested |
| Live test against a real GHL sub-account | **Needs customer input** (section 10) |

---

## 2. Connecting GoHighLevel

**BlackSync → Integrations → GoHighLevel → Connect.**

Use one of:
- **OAuth** (recommended).
- A **Private Integration Token** plus the **Location ID**. The token needs these scopes: contacts, calendars, calendars/events, opportunities, conversations, users and locations/tasks, all read and write.

How credentials are handled:
- They are stored encrypted and scoped to your account.
- They never reach the voice agent itself. Calendar actions on a call go through BlackSync's server, which uses your connection.
- A calendar from a different GHL location is refused.

The GoHighLevel page has a **Test connection** button. It checks the token, the location, calendars, users and free slots, and changes nothing.

---

## 3. GHL calendar on live calls

**Setup:**
1. Agent → Actions → Booking.
2. Turn on booking.
3. Choose **GoHighLevel**.
4. Pick the calendar and the time zone.

Optionally, on Integrations → GoHighLevel, choose the user that booked appointments are assigned to.

**During a call the agent can:**
- Offer open times. These come from GHL's free slots for that calendar, so its durations, buffers, working hours and assigned users all apply.
- Book. The time is re-checked just before booking. If the same contact is already booked at that time, the agent gets the existing appointment back instead of making a second one.
- Find the caller's existing appointment, matched by the caller's own phone number or their GHL contact ID. This is how the caller is verified before any change.
- Confirm, reschedule (the new time is re-checked first) or cancel it.

**What the agent says depends on what GHL answers:**
- The agent only says a time is booked, moved or cancelled after GHL confirms it.
- If GHL refuses (for example, the slot was just taken), the agent offers other times.
- If GHL doesn't answer, the agent says it will have the team confirm. It never claims success.

---

## 4. Starting calls from GoHighLevel workflows

**How to set it up:**
1. In a GHL workflow, add a **Custom Webhook** action: `POST https://blacksync.si/api/v1/triggers`.
2. Add the header `Authorization: Bearer <BlackSync API key>`.
3. Add a custom data field `event` with one of:
   - `new_lead`
   - `callback_request`
   - `appointment_confirmation`
   - `appointment_reminder`
   - `no_show`
   - `reactivation`
   - `tag_added`
   - `stage_changed`

BlackSync reads GHL's standard webhook body. That includes:
- contact ID, name, phone, email;
- location;
- the `calendar` block (appointment ID and start);
- any custom data.

**Which agent calls:**
- Map each event to an agent under Integrations → GoHighLevel, or send `agent_id` in the custom data.
- Anything sent in `variables` becomes the agent's `{{placeholders}}`.

**Safeguards, in the order they are checked:**

| Check | Result |
|---|---|
| Wrong GHL location | 403 `wrong_location` |
| Same event for the same contact and appointment that day, or the same `idempotency_key` | 200 `duplicate` (no second call) |
| More than 60 triggers per minute for the account | 429 |
| `reactivation` without `consent.granted = true` | 422 `consent_required` |
| Contact has DND set, opted out, or is on the do-not-call list | 422 `suppressed` |
| Contact was called in the last 30 minutes (stops tag and stage webhook loops) | 409 `loop_guard` |
| Outside the contact's local calling hours (8 AM–9 PM) | Accepted; waits for the next allowed time |
| Agent paused | Recorded as failed, with the reason |
| Busy line or carrier hiccup | Retried, up to 4 attempts |

- `scheduled_for` (ISO time) schedules a callback.
- To check on a trigger: `GET /api/v1/triggers/{id}`.
- To cancel a pending trigger: `DELETE /api/v1/triggers/{id}`.

---

## 5. After every call (BlackSync → GHL)

These existed already:
- **Note**: summary, outcome, duration and recording link.
- **Outcome tag**.
- **Pipeline stage move**, if you've mapped one.
- **DND set** when the person opts out.

New:
- **Transcript note**, which can be switched off.
- **Tags**:
  - `ai-transferred` / `ai-transfer-failed`;
  - `ai-dnc`;
  - your own extra tags per outcome.
- **Callback task**, assigned to the user you choose. It's due at the time the caller asked for, or the next day.
- **Custom fields**: map any extracted field, plus summary, outcome, duration, next action, appointment time and transfer status, to GHL custom fields. For example: `coverage_interest=contact.coverage_interest`.
- **Retries**: if GHL is down, the sync retries after 5 min, 30 min, 2 h and 12 h. Each attempt, and the final give-up, shows in the GoHighLevel activity log.
- If part of a sync fails, the activity log says which part (for example, "Not synced: task").

---

## 6. Radar (who to call next)

Radar reads GHL calendar events, tasks and tags and adds these plays:
- **Missed appointment**: a no-show in the last 30 days with nothing rebooked.
- **Callback due**: an open "call back" task that's due.
- **Overdue follow-up**: any overdue task.
- **Interested, no appointment**: tagged interested, with no upcoming appointment.

Reactivation ("revive") is skipped for contacts whose GHL tags show no consent. Radar launches go through the same do-not-call, suppression and calling-hours checks as every other call.

---

## 7. API and MCP for external AI agents

**REST:**
- Base URL: `https://blacksync.si/api/v1`.
- Header: `Authorization: Bearer bsk_…`. Create keys under Integrations → API.

| Method | Path | Purpose |
|---|---|---|
| GET | `/me` | Account |
| GET | `/agents` | Agents |
| GET / POST | `/contacts` | List or add contacts |
| POST | `/calls` | Start one call |
| GET | `/calls`, `/calls/{id}` | Status, outcome, summary, transcript, recording |
| POST / GET | `/triggers` | Queue a trigger, or list them |
| GET / DELETE | `/triggers/{id}` | Check or cancel a trigger |
| GET | `/agents/{id}/availability?date=YYYY-MM-DD&time_of_day=morning` | Open times |
| GET | `/appointments?agent_id=…&phone=…` | A person's upcoming appointments |
| POST | `/appointments` | Book. Body: `{agent_id, start, name, phone, email}` |
| PATCH | `/appointments/{id}` | Reschedule (`start`) or set `status` to `confirmed` / `cancelled` |

Calendar errors come back as `{error, message}`:
- `slot_unavailable` (409);
- `rejected` (422);
- `calendar_unavailable` (503);
- `no_calendar` (400).

**Completion events:** outgoing webhooks send `call.completed` (outcome, summary, duration, meeting time, extracted data) and `meeting.booked`; fetch `GET /calls/{id}` for the transcript and recording. Set them up under Integrations → Webhooks.

**MCP:** `https://blacksync.si/api/mcp` (OAuth). New tools:
- `check_availability`
- `list_appointments`
- `book_appointment`
- `change_appointment`
- `trigger_call`

These sit alongside the existing tools for contacts, calls, campaigns and Radar.

**Access control:** an admin can switch off API and MCP access for an account at any time. The change is audited, and it doesn't touch credits or billing.

---

## 8. AI models and your own Mistral key

- By default, calls run on BlackSync's models, at no extra cost beyond calling credits.
- Optional: Agent → Model → **Use your own Mistral API key**.
  - The key is checked with Mistral before it's saved, then stored encrypted. Only the last 4 characters are shown.
  - It's used only for agents set to a Mistral model, and only on the server side.
- **Fallback:** if your key fails during a call (revoked, or over quota), the agent switches to your chosen fallback model on BlackSync's key (default `gpt-4.1-mini`), so the caller never hears dead air.
- **Limits:** only Mistral keys are supported for now. Other providers (OpenAI, Anthropic) can be added the same way on request.

---

## 9. Compliance

Already in place:
- AI disclosure.
- Recording (configurable per agent).
- Do-not-call and suppression checks on every call.
- Local calling hours.
- Opt-outs written back to GHL as DND.
- Voicemail handling.
- Transfer with fallback to a callback.
- Retry limits.

Insurance agent scripts should include guardrails like these:
- no coverage advice, rates or eligibility;
- no medical, SSN or payment information;
- opt-outs honored immediately;
- consent required for reactivation.


---

## 10. Launch checklist (per customer)

1. **Connect GHL**: OAuth, or a Private Integration Token and Location ID for the sub-account.
2. **Choose the booking calendar.** Optionally also choose the user booked appointments are assigned to, and the user who gets callback tasks.
3. **Phone number:** buy a BlackSync number, or verify an existing one to use as caller ID.
4. **Transfer number**, if live transfers are wanted.
5. **Consent data:** which GHL tag or custom field marks consent to automated calls.
6. **Workflows:** which GHL workflows send which trigger events (section 4).
7. **One supervised test call to a test number** for each agent. Then un-pause the agents.

---

## 11. Testing

All tests run against a simulated GoHighLevel API (the `tests/test_ghl.py` suite, now part of CI):
- Live-call booking:
  - book, then book again (deduplicated);
  - slot taken;
  - find by caller phone, confirm, reschedule, cancel;
  - GHL down → "can't confirm" (never a false success).
- Isolation: one account can't use another's GHL or a foreign location's calendar.
- Triggers:
  - GHL webhook body, duplicates, consent, DND, wrong location, bad event, bad key;
  - paused agent;
  - outside calling hours (waits);
  - cancel;
  - loop guard.
- Public API: availability and appointments (including the slot-taken 409 and cancel).
- After-call sync: transcript note, tags, task and custom fields; GHL outage → retry → success.
- Radar: GHL plays and the consent rule.
- Own Mistral key: rejected bad key, encrypted storage, reaches only the voice worker, fallback model.
- Admin API/MCP access switch and complimentary entitlements.

The broader regression suite (356 tests) passes.

**Not yet verified:** calls against a real GHL sub-account. This needs item 1 of section 10, and is the first step after you connect.
