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
| GET | `/contacts?phone=&limit=` | List contacts, newest first; `phone` filters to one number (any format) |
| POST | `/contacts` | Add a contact, or update the one with that phone number |
| GET | `/contacts/{id}` | One contact |
| PATCH | `/contacts/{id}` | Change a contact (send only what changes) |
| DELETE | `/contacts/{id}` | Remove a contact (its past calls stay in call history) |
| POST | `/calls` | Have an agent call a contact or a number now |

## Contacts

### Variables

`variables` are custom call variables. Each one can be used as `{{name}}` in the agent's script.

- **Names** are stored lowercase with spaces turned into underscores: `"Loan Amount"` becomes `loan_amount`.
- **Values** are stored as text, up to 500 characters. Numbers and booleans are accepted.
- **Merging:** sent variables merge into the contact's current ones. An empty string (`""`) or `null` removes a variable.
- **Old name:** `custom_fields` is still accepted as a request field. Responses return the variables under `custom_fields`.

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

## Errors

| Code | Meaning |
| --- | --- |
| `400` | The request is invalid (for example a bad phone number or an unknown status) |
| `401` | The API key is missing or wrong |
| `402` | Not enough credits to place a call |
| `404` | Not found in this account |
| `422` | The JSON body doesn't match the shapes above |
