# BlackSync public API (v1)

Base URL: `https://blacksync.si/api/v1`

Authenticate every request with an account API key (create one under **Integrations → API keys**):

```
Authorization: Bearer bsk_…
Content-Type: application/json
```

A key only sees its own account. Anything in another account answers `404`.

## Endpoints

| Method | Path | What it does |
| --- | --- | --- |
| GET | `/me` | Check a key; returns the account and its credit balance |
| GET | `/agents` | List agents (`id`, `name`, `status`) |
| GET | `/campaigns` | List campaigns (`id`, `name`, `status`) |
| GET | `/contacts?limit=&cursor=&offset=&phone=` | List contacts, newest first, paginated (see below); `phone` finds one number in any format |
| POST | `/contacts` | Add a contact, or update the one with that phone number |
| GET | `/contacts/{id}` | One contact |
| PATCH | `/contacts/{id}` | Change a contact (send only what changes) |
| DELETE | `/contacts/{id}` | Remove a contact (its past calls stay in call history) |
| POST | `/calls` | Have an agent call a contact or a number now |
| GET | `/calls?limit=`, `/calls/{id}` | Recent calls / one call with transcript |
| POST | `/skip-trace` | Property owner lookup (Lead Finder) |
| GET | `/skip-trace/{id}` | A lookup already run (free) |
| POST | `/skip-trace/batch` | Many addresses in the background |
| GET | `/skip-trace/batch/{id}` | Batch progress and results |

## Contacts

### Variables

`variables` are custom call variables. Each one can be used as `{{name}}` in the agent's script.

- **Names** are stored lowercase with spaces turned into underscores: `"Loan Amount"` becomes `loan_amount`.
- **Values** are stored as text, up to 500 characters. Numbers and booleans are accepted.
- **Merging:** sent variables merge into the contact's current ones. An empty string (`""`) or `null` removes a variable.
- **Old name:** `custom_fields` is still accepted as a request field. Responses return the variables under `custom_fields`.

### GET /contacts (list and paginate)

The list is newest first.

**Query parameters:**

| Parameter | What it does |
| --- | --- |
| `limit` | Page size, 1–500 (default 50) |
| `cursor` | Pass the previous page's `next_cursor`. This is stable while new contacts arrive. |
| `offset` | Skip this many contacts. Simpler, but pages shift if contacts are added meanwhile. |
| `phone` | Find one number, in any format |

**Response:**

```json
{"contacts": [...], "total": 1834, "limit": 500, "offset": 0,
 "has_more": true, "next_cursor": "MjAyNi0xMi0yMlQ…", "next": "https://…/api/v1/contacts?limit=500&cursor=…"}
```

Keep requesting `next` (or `cursor=next_cursor`) until `has_more` is false. `total` counts every matching contact.

### POST /contacts (create or update by phone)

```json
{
  "phone": "+14155550142",
  "name": "Dana Lee",
  "email": "dana@example.com",
  "company": "Lee Homes",
  "role": "Owner",
  "notes": "Requested a quote",
  "tags": ["web-form"],
  "campaign_id": "uuid (optional)",
  "variables": {"loan_amount": 250000, "city": "Austin"},
  "upsert": true,
  "call_with_agent_id": "uuid (optional: the agent calls them right away)"
}
```

Only `phone` is required. A phone number in any common format is normalised to E.164 (US numbers get `+1`).

If the number is already the main phone of a contact in the account, that contact is updated and nothing is duplicated:

- **Fields:** non-empty fields replace the old values, and blank or missing fields leave them as they are.
- **Tags and variables:** both merge with what the contact already has.
- **Campaign:** `campaign_id` moves the contact into that campaign.
- **Status:** it isn't changed.
- **Response:** `200` with `"created": false`.

A new contact returns `201` with `"created": true`.

To always create a new contact (the old behaviour), send `"upsert": false`.

Response (both cases):

```json
{
  "id": "uuid", "name": "Dana Lee", "phone": "+14155550142", "email": "", "company": "Lee Homes",
  "status": "new", "tags": ["web-form"], "custom_fields": {"loan_amount": "250000", "city": "Austin"},
  "campaign_id": "uuid", "source": "api", "created": true
}
```

The `call_id` field is also returned when `call_with_agent_id` was sent.

### PATCH /contacts/{id}

Send only what changes. Every field is optional.

```json
{
  "name": "Dana Lee-Park",
  "phone": "+14155550143",
  "email": "", "company": "", "role": "", "notes": "",
  "status": "interested",
  "tags": ["web-form", "hot"],
  "campaign_id": "uuid or null",
  "do_not_call": true,
  "variables": {"city": "Dallas", "loan_amount": ""}
}
```

How the fields behave:

- **`tags`:** replaces the list.
- **`campaign_id: null`:** takes the contact out of its campaign.
- **`variables`:** merge, and `""` removes one.
- **`status`:** must be a pipeline status, such as `new`, `interested`, `callback`, `meeting_booked` or `not_interested`. Any other value returns `400`.

Returns the updated contact.

### DELETE /contacts/{id}

Returns `204`. The contact's calls stay in call history, unlinked from the contact.

## Lead Finder (skip trace)

`POST /skip-trace` with `{"address": "123 Main St, Erie, PA 16503", "max_price_cents": 15}` (or `street`, `city`, `state`, `zip`).

Pricing is the same as Lead Finder in the app:

- **Order:** free daily lookups are used first, then prepaid lookup credits, then the lookup balance.
- **Free cases:** no match is free, and a repeat address is free.
- **Price ceiling:** `max_price_cents` is the most the caller accepts per paid lookup. Today's price is used if it's at or under that.
- **No accepted price:** the API answers `402` with `{"code": "confirm_price", "price_cents": N}` and charges nothing.
- **Response:** `{id, found, owner: {name, mailing_address}, phones: [{number, type, dnc}], emails, cached, account}`.

`POST /skip-trace/batch` takes `{"addresses": [...], "max_price_cents": 15}` and answers `202`. Poll `GET /skip-trace/batch/{id}` until `status` is `done`.

## Call recordings

Every call from `GET /calls`, `GET /calls/{id}`, the `call.completed` webhook and MCP `get_call` has a `recording_url` field. It is `null` when the call has no recording.

- The link is signed for that one call of your account. It plays with no sign-in, so share it only where your account's calls belong.
- Opening it redirects to a fresh short-lived MP3 URL, so it works directly in an `<audio>` player.
- API and MCP reads return a link valid for 7 days, renewed on each read. Links in `call.completed` and in BlackSync CRM call activities last a year.
- While the recording is still processing, the link answers `404` with `"error": "processing"` and `Retry-After: 30`.

## Caller lookup (inbound calls)

Phone Numbers → **Caller lookup**. Before the agent says hello, BlackSync looks the caller's number up in a connected
CRM (GoHighLevel and the other CRMs that map fields) and/or a URL you host. What it finds fills the opening line's
`{{fields}}` (`{{first_name}}`, `{{full_name}}`, any custom field by its slug, GoHighLevel's `{{stage}}`,
`{{pipeline}}` and custom fields) and gives the agent a short note about the caller.

- Time limit: 2 seconds before the agent answers. With **Give slow lookups more time** on, a lookup that isn't back
  by then gets up to 8 seconds more: the agent says a hold line ("Give me just a second while I pull up your info"),
  then greets the caller with what was found.
- Your URL gets a POST: `{"event": "caller.lookup", "caller_phone": "+1…", "our_number": "+1…", "sent_at": "…"}`,
  signed like webhooks (`X-BlackSync-Signature: sha256=<HMAC-SHA256 of the raw body with the lookup secret>`).
- Reply `200` with `{"found": true, "first_name": "…", "full_name": "…", "email": "…", "fields": {"lead_source":
  "Zillow"}, "notes": "…"}`. Anything else (404, `{"found": false}`, an error, too slow) means not found and the
  agent answers as usual.
- **Test a number** runs the lookup for one phone number and shows the fields and how long it took.

## Webhooks

Register a URL under **Integrations → Webhooks**. Events:

- `call.completed`
- `meeting.booked`
- `contact.qualified` (outcome is interested, qualified, meeting_booked or transferred)
- `contact.created`

**Send test** posts one sample event to that webhook's own URL, with no retries.

Body: `{"id": "evt_…", "event": "...", "created_at": "...", "data": {...}}`.

`call.completed` data includes `call_id`, `direction` (`outbound`, `inbound` or `web`), `caller_phone` (the number
that called in, inbound only), `contact_phone` (the other party on any call), `our_number`, `to_phone` (the number
dialed: our own number on inbound calls), `summary`, `outcome`, `extracted_data`, `transcript`
(`[{"role", "text"}]`) and `recording_url`. No polling needed.

Headers:

| Header | Value |
| --- | --- |
| `X-BlackSync-Event` | The event name |
| `X-BlackSync-Delivery` | The event id; the same on every retry, so receivers can ignore repeats |
| `X-BlackSync-Attempt` | The attempt number |
| `X-BlackSync-Signature` | `sha256=` + the HMAC-SHA256 of the raw body, keyed with the webhook secret (`whsec_…`) |

**Retries:** a timeout, network error, `429` or `5xx` is retried after about 10 seconds, 1 minute and 5 minutes. Pending deliveries are stored, so a restart or deploy doesn't drop them. Each webhook's **Recent deliveries** list (last 7 days) shows delivered, retrying and failed events, with **Resend** for failed ones (same event id). Other `4xx` responses are not retried. The receiver should answer 2xx within 10 seconds.

## n8n and Zapier

- **Push leads in:**
  - Use an HTTP Request node (n8n) or "Webhooks by Zapier → Custom Request".
  - Send `POST /contacts` with the extra columns under `variables`.
  - Re-sending the same phone updates the contact, so re-runs are safe.
- **Get outcomes back:**
  - Use a Webhook trigger node (n8n) or Catch Hook (Zapier), and register its URL for `call.completed`, `contact.qualified` and `meeting.booked`.
  - Route on `event` and `data.outcome`.
- **Skip trace:**
  - `POST /skip-trace` with `max_price_cents`. If `found` is true, `POST /contacts` with the owner's first phone.
  - A `402 confirm_price` response means the price is above `max_price_cents`.

The same guide is in the app at `/api-docs`.

## Errors

| Code | Meaning |
| --- | --- |
| `400` | The request is invalid (for example a bad phone number or an unknown status) |
| `401` | The API key is missing or wrong |
| `402` | Not enough credits or funds, or a lookup price to accept (see `code`, `price_cents`) |
| `429` | Too many requests; wait for `Retry-After` |
| `404` | Not found in this account |
| `422` | The JSON body doesn't match the shapes above |
