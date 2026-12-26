# Morning status: 22 Dec 2026

Production runs **54bbf50** on blacksync.si. CI ("App regression checks") is green on that commit.

## What shipped today

### Calls
- Agents say "leads" correctly.
- During a booking the agent says "Gotcha, give me about five seconds", and it no longer reads a recap out loud.
- Quiet-line timing: the first check-in comes 9 s after the opening and the hang-up 8 s later. Mid-booking it waits about 13 s.
- Bandwidth 429/5xx errors are retried. The carrier's reason for a failed dial is saved, internal only.
- Nightly call review is in Admin → Call review: failure patterns from transcripts, plus dial health. It is admin-only and nothing is emailed.
- Opener A/B tests: up to 3 alternate first lines per agent. Results show in the editor and on Analytics.
- New voices: Tyler (3rd card) and Maddy (4th card).

### Customer app
- **First run:** a single "Getting started" path on the dashboard.
  - The agent builder has Marketing use cases.
  - CRM contact-creation settings are clearer.
- **Agent editor:**
  - A live agent can't be saved with an empty script or voice.
  - Saving a live agent says the next call uses the change.
  - The voice button shows the voice's name.
  - No sideways scroll on phones.
- **Campaigns:** phone cards with status and progress. Pause works from the list; Resume and Start open the campaign so its checks run.
- **Contacts:** summary cards no longer cut off their labels on phones.
- **Call page:** live state, tidy phone numbers, and a clear empty state for collected details.
- **Analytics:** a one-line "is this working?" verdict, plus opener A/B results.
- **Billing:** a "What a call costs" card.
  - Credits only, headed "From 0.8 credits/min".
  - Each agent's rate, plus plain rules: unanswered calls are free, short calls and voicemails pay only the phone line, and the first browser-test minutes are free.

### Pricing
- GPT-4.1 mini is now **0.8 credits/min (was 0.9)**, so the 0.8 headline is a rate every account can use.
- Nothing else changed:
  - Agents with no model set still pay 0.9.
  - Flash models stay locked per account.
  - An admin-saved mini rate other than the old 0.9 default is kept.

### Public API and integrations (docs in the app at `/api-docs` and in `docs/public-api.md`)
- `POST /api/v1/contacts`:
  - accepts `variables`;
  - updates by phone instead of duplicating (`"created": false`; `"upsert": false` keeps the old behaviour).
- New `GET`, `PATCH` and `DELETE /api/v1/contacts/{id}`.
- `GET /api/v1/contacts` pages: `limit` up to 500, a stable `cursor` or `offset`, plus `total`, `has_more` and a `next` link.
- Webhooks:
  - New `contact.qualified` event.
  - Payloads are signed.
  - Retries are stored in the database (10 s, 1 min, 5 min) and survive deploys.
  - Each webhook card has a delivery log (7 days) with Resend.
  - Send test can pick the event.
- Skip trace (Lead Finder) API:
  - `max_price_cents` is now a ceiling, not an exact match.
  - A `402` includes `code` and `price_cents`, and nothing is charged.
- Admin/MCP tool `update_crm_sync` turns CRM call logging and contact creation on or off.

## What to watch
- **Webhook deliveries:**
  - Look at the delivery logs, and the `webhook_delivered` / `webhook_sweep_failed` server logs, the first time customer automations fire.
  - The sweeper runs every 15 s.
  - A send cut off mid-flight is resent after 2 min with the same event id.
- **Failed dials:**
  - Admin → Call review → Dial health now shows the saved carrier reason. No new failures had arrived at the time of writing.
  - If one account's campaign shows "couldn't be placed" again, the reason will be there.
- **GPT-4.1 mini price:** if an admin had saved a custom mini rate, it wins over the new 0.8. Check Admin → Billing settings shows 0.8 for GPT-4.1 mini.
- **Contacts upsert:** it matches a contact's main phone only, not extra numbers.
- **Tests:** two order-dependent tests in the wider suite (CRM speed-to-lead, GHL retry) failed once locally on timing, then passed. They're not in CI. Fix them if they show up again.

## Needs Zee
- **CRM contact creation:** turn on "Add new people to BlackSync CRM" on the BlackSync CRM integration (blacksync.si/integrations). Then confirm the next call logs to the CRM.
- **Contact cap:** the 50-contact cap one engine reported is not a BlackSync limit. The account already has more than 50 contacts, and there's no cap in the code or plan. Check the engine repo.
