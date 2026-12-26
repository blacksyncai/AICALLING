# BlackSync Skip Trace for n8n

Two workflows to import into n8n (Workflows → Import from File):

| File | What it does |
|---|---|
| `blacksync-skip-trace.json` | Webhook in → BlackSync skip trace → returns the owner, phones and emails |
| `blacksync-skip-trace-batch.json` | Webhook in with many addresses → runs a batch → waits until done → returns all results |

## Setup (2 minutes)

1. Import the file.
2. Open the **BlackSync skip trace** node (or **Start batch** / **Check batch**) → Credential → **Create new** →
   *Header Auth*: Name `Authorization`, Value `Bearer bsk_…` (your BlackSync API key). Save it as "BlackSync API key".
3. Activate the workflow. Copy the webhook's Production URL from the **Address in** node.

## Call it from your app

One address:

```
POST https://<your-n8n>/webhook/blacksync-skip-trace
{"address": "123 Main St, Erie, PA 16503"}
```

(or `street`, `city`, `state`, `zip` separately; optional `max_price_cents` caps the price per lookup once included lookups are used up)

Answer:

```json
{
  "id": "…", "found": true, "cached": false,
  "owner": {"name": "Dana Reyes", "first_name": "Dana", "last_name": "Reyes",
            "mailing_address": {"address": "PO Box 12", "city": "Erie", "state": "PA", "zip": "16512"}},
  "phones": [{"number": "+18145550101", "type": "mobile", "dnc": true}],
  "emails": ["dana.reyes@example.com"],
  "account": {"credits": 249, "free_remaining": 0, "balance_cents": 0, "price_cents": 15}
}
```

Batch:

```
POST https://<your-n8n>/webhook/blacksync-skip-trace-batch
{"addresses": [{"address": "123 Main St, Erie, PA 16503"}, {"street": "9 Oak Ave", "city": "Erie", "state": "PA"}]}
```

Returns `status`, `found`, `not_found`, `results` (same shape as above) once the batch finishes.

## Good to know

- A match uses one lookup; no match is free; an address already looked up comes back free.
- Up to 60 lookups a minute per account. Errors: `401` bad key, `402` out of lookups, `429` slow down.
- Phones carry the DNC flag — respect it before calling or texting.
