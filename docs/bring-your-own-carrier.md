# Bring your own carrier

Owners and managers can connect one outbound trunk per account under **Phone numbers → Call from your own carrier**. LiveKit carries the audio. The customer pays their carrier for calls routed through that trunk. BlackSync bills AI usage and waives the phone fee only on those calls.

## Twilio

1. Create an Elastic SIP trunk in the customer's Twilio project. Configure Termination and attach a SIP credential list.
2. Enter the Account SID and Auth Token for inventory checks. Supply the separate SIP username and password for LiveKit. If there are multiple trunks, enter the full termination domain.
3. Enter voice numbers in international format or leave the list empty to import up to 200. BlackSync checks the account's first 1,000 numbers on connect and on list changes.
4. Select the number on the agent, in a campaign rotation or as the API caller ID. Confirm the route with an authorized test call before starting a campaign. Saving the trunk does not test SIP authentication.

## Other SIP providers

Support must verify number ownership and the public SIP destination before configuring SIP_AUTHORIZATIONS. Use a JSON object such as
```json
{"organization-uuid":{"sip.telnyx.com":["+14155550123"]}}
```
Only approved combinations can be selected. Customers enter their SIP credentials and approved numbers.

## Operations

Set LIVEKIT_URL, LIVEKIT_API_KEY, LIVEKIT_API_SECRET and a stable SECRETS_ENCRYPTION_KEY. Stored credentials are encrypted. Disconnect removes the saved connection and requests trunk deletion. Update agent and campaign selections after removing a number. Inbound routing is unchanged.

[LC Phone](lc-phone.md) uses a separate verified caller ID flow over BlackSync's Twilio trunk. Normal phone and AI charges apply.
