# Your own numbers

The feature uses the customer’s existing LC Phone location for inventory and forwarding. BlackSync places outbound calls on its own Twilio Elastic SIP route. Customers keep LC Phone in HighLevel and supply no Twilio credentials.

An account that owns its numbers at its own carrier should use [bring your own carrier](bring-your-own-carrier.md) instead: LC Phone numbers cannot leave GHL, so they cannot be routed through another carrier.

## Operator setup

1. Each account turns the feature on itself under **Phone numbers → Your own numbers**, once it has connected a location. Nothing is sent to an account until it does. `LC_NUMBER_ORGS` is now an operator override: list organization UUIDs there to force the feature on for an account that cannot turn it on itself, and BlackSync support then manages that account's toggle. An org named there cannot turn the feature off from the app. Removing an ID disables its external caller IDs; clear any affected agent defaults and campaign pools first.
2. Configure the existing HighLevel integration through Nango or a sub-account private integration token. Keep existing CRM permissions, including `locations.readonly`, and request `phonenumbers.read` for inventory. Existing OAuth grants may require reconnection. BlackSync stores the Nango connection reference or the existing encrypted integration secret. Set a stable Fernet `SECRETS_ENCRYPTION_KEY` on the backend.
3. Configure BlackSync’s `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN` and `LIVEKIT_SIP_OUTBOUND_TRUNK_ID`. The outbound trunk must terminate on the same Twilio account and allow the selected caller ID. A number is added to that trunk’s allowed caller-ID list when its verification succeeds and removed again when the number is removed or the account turns the feature off; the update is best effort, so a trunk that restricts numbers still needs the IDs present when a LiveKit call is placed. Other carrier routes cannot substitute for this validation. Confirm availability of OutgoingCallerIds validation in the account and destination country before opening the feature to accounts.
4. Set `WEBHOOK_BASE_URL` to the public HTTPS origin serving the API. Preserve the exact URL and POST form for Twilio signature checking at `/api/lc-numbers/result/{attempt}`. Enable `RUN_STARTUP_JOBS`. The worker starts one challenge per 60 seconds by default, shared across organizations. Set `LC_VERIFICATION_INTERVAL` in seconds to accommodate lower carrier limits (minimum 30). PostgreSQL serializes workers using a transaction advisory lock. Use one worker for local SQLite.
5. Use the existing startup schema initializer. It creates `external_numbers` and adds nullable `campaigns.local_presence` and `call_logs.original_dialed_number`. It leaves existing numbers and campaigns unchanged.

## Customer setup

1. Connect the correct location under **Integrations → GoHighLevel**, then choose **Turn on my own numbers** under **Phone numbers → Your own numbers**. Turning it on adds nothing to the account’s live calling until a line is verified. Import lists up to 1,000 active numbers, including pool members, through the [HighLevel v3 LC Phone endpoint](https://marketplace.gohighlevel.com/docs/v3/ghl/phone-system/active-numbers.md). Import requires `data.isUnderLc` and skips numbers marked voice-disabled. If inventory access is unavailable, paste up to 100 LC Phone numbers per batch, one per line, ideally with country codes. Manual entries cannot establish LC inventory membership. Neither method authorizes dialing. **Turn off** stops using the account’s LC numbers at once, clears agent caller IDs that pointed at one, and takes verified IDs off the trunk.
2. Before enabling forwarding, arrange to answer each LC line directly. Select individual verification or a batch. Keep the page open and enter each displayed code on that line’s incoming verification call. The encrypted code is cleared when the attempt completes or expires. A failed or expired attempt needs an explicit retry. Removing a queued entry cancels it. A verification call already submitted may still arrive.
3. Only a signed successful [Twilio validation callback](https://www.twilio.com/docs/voice/api/outgoing-caller-ids) matching the fresh attempt, account, and Call SID with an OutgoingCallerId SID activates the number. Existing global verification cannot activate a different organization. If Twilio declines to issue a fresh challenge for a previously registered number, leave it inactive. An operator must resolve the old registration safely with Twilio or provide a separate compatible verification account and matching trunk. Removal revokes access locally and does not delete another account’s carrier registration. Remove stale mappings before switching locations.
4. Select an active number in **Agent → Actions → Call from** or select a pool of 2–100 owned and verified numbers in the campaign calling rules. Local presence prefers the destination’s North American area code, then a recognizable US state, then ordinary rotation. This estimates numbering geography, not current location. Retry policy, daily caps and warm-up rests still apply. Removed numbers in a saved pool require editing that pool.
5. Start an inbound campaign with a BlackSync number and the intended agent. Select that destination next to the LC line, then configure the exact displayed number under **HighLevel → Settings → Phone Numbers**. This page records the mapping only. It does not change HighLevel forwarding. Avoid forwarding loops and update destinations if the answering line changes.

Outside caller IDs can receive weaker STIR/SHAKEN attestation or spam labels. Verification does not guarantee Level A attestation, delivery or spam-free calling. Follow applicable consent, calling-hour and do-not-call requirements.

## Inbound attribution

Only configure `LC_TRUSTED_TRUNKS` for authenticated inbound LiveKit trunk IDs whose gateway strips caller-provided headers and supplies an authoritative E.164 original destination. Use a comma-separated list. Supply `X-Original-Called-Number`, optionally mapped to `bs.originalCalled`. The worker uses [LiveKit SIP attributes](https://docs.livekit.io/reference/telephony/sip-participant.md) or [a filtered SIP header RPC](https://docs.livekit.io/telephony/accepting-calls/workflow-setup.md#retrieving-sip-headers). The server checks the trusted trunk and the organization’s verified line-to-destination mapping. Without that evidence, `original_dialed_number` stays empty. Use separate answering numbers to distinguish lines via `our_number` when the original is unavailable. Caller ID and forwarding destination remain separate.

## API

Use an account API key. An example body for `POST /api/v1/calls` follows. The endpoint places a call. Use a mock transport in tests.

```json
{
  "agent_id": "00000000-0000-0000-0000-000000000001",
  "to_phone": "+14155550101",
  "name": "Alex",
  "email": "alex@example.com",
  "variables": {"city": "Oakland"},
  "ghl_contact_id": "example-contact",
  "from_number": "+14155550102"
}
```

The same caller override works for contact creation with `call_with_agent_id`, scheduled triggers and MCP `trigger_call`. Triggers use `phone` and require an event. `POST /api/v1/campaigns` creates outbound drafts. Both that endpoint and MCP `create_campaign` accept `caller_number_pool` (E.164 array), `number_rotation_enabled` and `local_presence`. Use MCP `list_phone_numbers` to see the separate `external` list. BlackSync rechecks the account’s authorized pool at dial time.

## Pre-release checks

With separate approval and an isolated test location, check OAuth scopes, challenge eligibility, callback delivery, Twilio and [LiveKit outbound caller ID](https://docs.livekit.io/telephony/making-calls/outbound-calls.md), and forwarded SIP metadata. No live provider behavior is established by the mock tests. See [Twilio SIP trunking](https://www.twilio.com/docs/sip-trunking) for account and caller-ID restrictions.
