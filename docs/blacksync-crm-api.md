# BlackSync CRM integration API (what crm.blacksync.ai must expose)

The calling app (blacksync.si) connects to BlackSync CRM natively with this API. The app side is built and
tested against exactly what is written here (`backend/app/services/crm/blacksync_crm.py`,
`backend/tests/test_blacksync_crm.py`). Anything the CRM does differently has to change in both places.

The CRM today is a Krayin (Laravel) app. This API maps straight onto Krayin's own tables: `persons`, `leads`
(with `lead_pipeline_id` / `lead_pipeline_stage_id`), `lead_pipelines`, `lead_pipeline_stages`, `activities`
(type `call` / `note`) and `tags`.

## Basics

- Base URL: `https://crm.blacksync.ai/api/blacksync/v1` (the app also accepts another HTTPS host the user
  types, for private installs).
- Auth: `Authorization: Bearer <token>`. One token per CRM workspace, created by an admin in
  **Settings → Integrations → BlackSync AI → Create token**. It's a Laravel Sanctum personal access token
  scoped to this API, shown once, prefixed `bsc_`. Every call acts as that workspace and must only see that
  workspace's data.
- JSON in and out. Every response is `{"data": ...}`. Lists add `"meta": {"next_cursor": "<opaque>" | null}`.
- Paging: `limit` (1–100, default 50) and `cursor` (the previous page's `next_cursor`).
- Errors: 401 bad or revoked token, 403 not allowed, 404 not found, 422 validation as
  `{"message": "...", "errors": {...}}`, 429 rate limited with `Retry-After`. The app shows `message` to the
  user, so keep it plain English.
- Times are ISO 8601 with a time zone (UTC is fine). Ids may be numbers or strings: the app treats them as
  strings.
- Phones are E.164 (`+15125550181`). Matching by phone must compare normalised numbers, not raw text.

## Objects

**Person**
```json
{"id": 1, "name": "Ana Ruiz",
 "contact_numbers": [{"value": "+15125550181", "label": "mobile"}],
 "emails": [{"value": "ana@example.com", "label": "work"}],
 "organization": {"id": 3, "name": "Ruiz Homes"} ,
 "tags": ["Seller"], "source": "Zillow", "do_not_call": false,
 "created_at": "...", "updated_at": "...", "last_activity_at": "...",
 "stats": {...}, "lead": {...}}
```
`stats` and `lead` only when asked with `include=stats,lead`:
- `stats`: `{"calls": 4, "connected_calls": 1, "last_call_at": "...", "last_call_result": "No answer",
  "last_inbound_at": "...", "last_inbound_kind": "email|sms|call|form"}`. Counts cover every call logged in
  the CRM, including the ones the app logged.
- `lead`: the person's most recently updated lead, `{"id", "status", "stage_name", "updated_at", "closed_at"}`.

**Pipeline**
```json
{"id": 7, "name": "Sellers", "is_default": true,
 "stages": [{"id": 70, "code": "new", "name": "New", "sort_order": 1},
            {"id": 72, "code": "won", "name": "Won", "sort_order": 5},
            {"id": 73, "code": "lost", "name": "Lost", "sort_order": 6}]}
```
The `won` / `lost` codes mark closed stages (the app never moves a closed lead).

**Lead** (a card on a pipeline board)
```json
{"id": 100, "title": "Ana Ruiz (BlackSync AI)", "person_id": 1, "pipeline_id": 7, "stage_id": 71,
 "status": "open|won|lost", "source": "BlackSync AI", "updated_at": "...", "closed_at": null,
 "person": {...}}
```
`person` only with `include=person`.

## Endpoints

| Method & path | What it does |
|---|---|
| `GET /me` | `{"data": {"workspace": {"id", "name"}, "user": {"id", "name", "email"}}}`. Used to check the token and name the connection. |
| `GET /persons` | Filters: `phone` (E.164, exact after normalising), `email`, `tag` (ids, comma-separated), `pipeline_id`, `stage_id` (people with an open lead there), `created_since`. `order`: `created_at_desc` (default), `created_at_asc`, `last_activity_desc`. `include=stats,lead`. Paged. |
| `POST /persons` | Body: `name`, `contact_numbers[]`, `emails[]`, `organization_name` (find or create the organization), `source`. Returns the person. |
| `PATCH /persons/{id}` | Body: any of `name`, `do_not_call` (bool), `tags` (names). `do_not_call: true` must also stop the CRM's own dialer from calling them. |
| `GET /tags` | `[{id, name}]` |
| `GET /pipelines` | All pipelines with stages, in board order. |
| `PUT /pipelines/by-name` | Body: `{"name", "stages": [{"code", "name"}]}`. Creates the pipeline or reuses the one with that name, adds any missing stages (matched by name), and returns it with its stages. Used for the "BlackSync AI" calling pipeline. |
| `GET /leads` | Filters: `person_id`, `pipeline_id`, `stage_id`, `status` (`open` default). `include=person`. Paged, oldest first in a stage (the agent calls in that order). |
| `GET /leads/{id}` | One lead. |
| `POST /leads` | Body: `title`, `person_id`, `pipeline_id`, `stage_id`, `source`. Returns the lead. |
| `PATCH /leads/{id}` | Body: `stage_id`. Moving to a `won`/`lost` stage closes it. |
| `GET /activities` | Filters: `person_id`, `type`, `since`. Newest first. Fields: `id, type, title, comment, created_at`. |
| `POST /activities` | Logs a finished AI call (below). |

### Logging a call: `POST /activities`

```json
{"type": "call", "external_id": "blacksync-call-<call uuid>", "is_done": true,
 "title": "AI call: Interested",
 "comment": "BlackSync AI call: Interested\nAgent: Maya · Duration 1:35\n\n<summary>\n\nCall details and recording: <url>",
 "person_id": 1, "lead_id": 100,
 "schedule_from": "2026-12-18T15:00:00+00:00", "schedule_to": "2026-12-18T15:01:35+00:00",
 "additional": {"outcome": "interested", "outcome_label": "Interested", "direction": "outbound",
                "duration_seconds": 95, "agent": "Maya", "summary": "...", "transcript": "Agent: ...\nCustomer: ...",
                "call_url": "https://blacksync.si/calls/<id>", "meeting_time": "", "meeting_link": "",
                "connected": true}}
```
- **Idempotent on `external_id`:** the app retries on timeouts, so a second POST with the same `external_id`
  must update the first activity, not add another one.
- `lead_id` may be null: the activity then sits on the person only.
- Show it on the person's and the lead's timeline like any call, with the transcript viewable. The `call_url`
  link opens the recording and details in the app.

## What the app does with it

- **Connect:** the user pastes the token (address defaults to crm.blacksync.ai). The app calls `GET /me`.
- **Every finished call:** find the person by phone, then email; create them only if the connection allows it.
  Then `POST /activities` and, if the user mapped call results to stages, move their open lead in the chosen
  pipeline (`GET /leads?person_id&pipeline_id` → `PATCH`, or `POST /leads` when none exists). It never moves a
  closed lead and never moves one backwards unless told to.
- **Do not call:** `PATCH /persons/{id}` with `{"do_not_call": true}`.
- **Calling pipeline:** `PUT /pipelines/by-name` with name "BlackSync AI". Leads dragged into the queue stage
  are read with `GET /leads?stage_id&include=person`, called, then moved with `PATCH /leads/{id}`.
- **Import / speed to lead:** `GET /persons` with filters and `created_since`.
- **Radar:** `GET /persons?include=stats,lead&order=last_activity_desc` (and `created_at_asc` for old leads).
- **Agent context:** `GET /activities?person_id&limit=5` before a call.

## Rate and size

- Expect bursts of up to about 10 requests a second per workspace during campaigns. A 429 with `Retry-After`
  is fine; the app backs off.
- Transcripts can be up to about 60 KB of text.
