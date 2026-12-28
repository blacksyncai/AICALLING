# Bring your own carrier

An account can connect the phone provider it already pays for. Its calls then leave over the account's own trunk
with one of the account's own numbers as the caller ID, instead of BlackSync's Twilio trunk. LiveKit still carries
the agent audio; the account's carrier terminates the public phone call and bills the minutes.

## What the account connects

- **Twilio** — the account's Account SID and Auth Token. BlackSync reads the account's name, its numbers and the
  termination address of its own Elastic SIP trunk (`<domain>.pstn.twilio.com`). The account needs an Elastic SIP
  trunk in its Twilio project; without one there is no address to send calls to.
- **Any other SIP provider** — the SIP address (`sip.telnyx.com`), username and password. BlackSync cannot list a
  third-party provider's numbers, so the account types the numbers it calls from.

Either way BlackSync creates one LiveKit outbound trunk per account and keeps its address, credentials and number
list in step. Credentials are Fernet-encrypted with `SECRETS_ENCRYPTION_KEY` and never returned by the API.

## Setup

1. `LIVEKIT_URL`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET` and a stable `SECRETS_ENCRYPTION_KEY` must be set. No
   platform carrier is needed for these accounts, so `LIVEKIT_SIP_OUTBOUND_TRUNK_ID` may stay empty when every
   account brings its own carrier.
2. The account opens **Phone numbers → Call from your own carrier** and connects. Owners and managers only.
3. The account lists the numbers it calls from. Each one becomes a caller ID on that account's trunk and shows up
   wherever a caller ID is picked: **Agent → Actions → Call from**, campaign rotation pools, and the public API's
   `from_number`.
4. Calls from those numbers are placed through the account's trunk. **Disconnect** deletes the LiveKit trunk and the
   stored credentials, and calls fall back to BlackSync's line.

## Differences from a BlackSync number

- **No phone-line fee.** `phone_minute_fee` is not charged for an account with its own carrier: the account pays its
  carrier for the minutes. AI time is charged as usual.
- **Recording.** A Twilio-trunk recording no longer applies, so `RECORDING_PROVIDER=twilio` falls back to the worker
  recording on these calls.
- **Caller ID trust is the carrier's.** Twilio credentials are checked against the Twilio API, but a third-party SIP
  password is taken as given: BlackSync cannot prove the account owns a number it typed. A number the carrier does
  not allow fails at dial time, which the call log reports.
- **Inbound is unchanged.** These are outbound caller IDs. Inbound still needs a BlackSync number, or the account
  forwarding to one.

## LC Phone numbers cannot use this

GHL/LC Phone numbers live on GHL's own Twilio account and GHL exposes no SIP termination or credentials for them, so
they cannot be originated from an account's own carrier — not even as a caller ID, since another Twilio account
cannot verify a number it does not own. LC numbers stay with the path in [lc-phone.md](lc-phone.md). To route voice
through its own carrier an account must own the numbers at that carrier.
