"""
More help-center articles, for features added after the first help center (written from the app's own screens).
Seeded like kb_seed.ARTICLES: missing slugs are added on startup, edited articles are never overwritten.
"""

from __future__ import annotations

MORE_ARTICLES: list[dict] = [
    {
        "slug": "bsa-speech-recognition", "category": "agent_builder", "title": "BSA speech recognition (listening model)",
        "summary": "BlackSync's newest listening model: better transcripts and turn-taking on English calls. On by default.",
        "body": """BSA speech recognition is BlackSync's newest listening model. It writes the transcript and tells from how the caller speaks when they've finished talking, so the agent talks over people less.

- It's on by default for English agents. Other languages use the standard listening model.
- Turn it on or off per agent: open the agent → Voice & Model → Voice settings → BSA speech recognition.
- If you turn on Hide card numbers live, that agent uses the standard listening model instead of BSA.

If an agent still cuts people off, raise "Wait after they stop talking" in the same section.""",
    },
    {
        "slug": "words-to-listen-for", "category": "agent_builder", "title": "Words to listen for (names and terms the agent hears correctly)",
        "summary": "List product names, local places and industry words so the agent hears them correctly.",
        "body": """If the agent mishears names or special words, add them under the agent → Voice & Model → Voice settings → Words to listen for. Put one per line or separate them with commas: product models, local towns and streets, industry words.

You don't need to add the basics: your business name, the agent's name and each contact's name and company are added on every call automatically.

This only changes what the agent hears. To change how the agent says a word, use the pronunciation dictionary.""",
    },
    {
        "slug": "hide-card-numbers", "category": "account_settings", "title": "Hide card and social security numbers",
        "summary": "Card and social security numbers are hidden from transcripts, summaries and your CRM. Recordings still have the audio.",
        "body": """There are two settings:

1. Account setting (on by default): Account → Calling limits → Hide card and social security numbers. If a caller reads out a card or social security number, it never appears in transcripts, summaries or your CRM. Recordings still contain the audio.
2. Per agent, Hide card numbers live: the agent → Voice & Model → Voice settings. The agent never even hears the numbers during the call. Use it for calls where people read out payment details. That agent uses the standard listening model instead of BSA speech recognition.

Saved transcripts hide these numbers either way while the account setting is on.""",
    },
    {
        "slug": "voice-settings-extras", "category": "agent_builder", "title": "Voice settings: wait time, ambience, expressions, call length",
        "summary": "Fine-tune how the agent sounds and behaves on calls from Voice & Model → Voice settings.",
        "body": """Open the agent → Voice & Model. Besides voice, speed and volume you can set:

- Wait after they stop talking: how long the agent waits before it answers. Raise it if it talks over people; lower it if replies feel slow.
- Interruption sensitivity: how easily the caller can cut in.
- Office background ambience: plays subtle call-center noise on phone calls so it sounds like a sales floor.
- Voice expressions: lets supported voices add occasional expression and short pauses (no filler words). Allow occasional laughter is off by default.
- Max call length (minutes): the longest a call can run.
- Record phone calls: turn recordings on or off for this agent.

Some voices start louder by default. Volume shows the voice's default and you can change it. Always test with a call to your own phone after changing these.""",
    },
    {
        "slug": "smart-callbacks", "category": "phone_numbers", "title": "When people call you back (Smart Callback Recognition)",
        "summary": "When a contact calls back one of your outbound numbers, an agent answers knowing who they are and why you called.",
        "body": """Turn this on under Phone Numbers → Smart Callback Recognition.

When someone you called calls your number back, your agent answers knowing who they are and why you called. You choose:
- Use the contact's campaign details: their name and your list's columns (like the property address).
- Pick up where you left off: if you spoke before, the agent gets a summary of that call.
- Answer with the agent that called them: same voice, script and booking settings.
- Update your CRM after callbacks: results sync like any other call.
- Recognize callbacks for: how long after your last call to them a callback is recognized.

Once they talk to you, your campaigns stop redialing them. A number with a live inbound campaign is always answered by that campaign's agent, which also gets the callback details.""",
    },
    {
        "slug": "carrier-call-forwarding-codes", "category": "phone_numbers", "title": "Forward your business number: carrier codes",
        "summary": "Dial codes for Verizon, AT&T, T-Mobile and landlines to forward calls to your BlackSync number.",
        "body": """First create an Inbound campaign under Campaigns, pick your BlackSync number and the agent that answers. The campaign page then shows these codes filled in with your number. Below, 1XXXXXXXXXX is your BlackSync number (1 + 10 digits) and XXXXXXXXXX is the 10 digits.

Dial from the phone you're forwarding:
- Verizon: all calls *72XXXXXXXXXX (off *73). Only calls you don't answer or decline: *71XXXXXXXXXX (off *73).
- AT&T: all calls **21*1XXXXXXXXXX# (off ##21#). No answer: **61*1XXXXXXXXXX# (off ##61#). Busy: **67*1XXXXXXXXXX#. On iPhone you can also use Settings → Phone → Call Forwarding.
- T-Mobile: all calls **21*1XXXXXXXXXX# (off ##21#). No answer: **61*1XXXXXXXXXX# (off ##61#). Busy: **67*1XXXXXXXXXX#. Unreachable: **62*1XXXXXXXXXX#.
- Most US business landlines (Comcast Business, Spectrum, Verizon Fios): all calls *72XXXXXXXXXX (off *73). No answer: *92XXXXXXXXXX (off *93). Busy: *90XXXXXXXXXX (off *91). Lift the handset, dial, wait for the confirmation tone, hang up.
- RingCentral, Google Voice, Dialpad: add the BlackSync number as a forwarding destination in the app's call handling or call forwarding settings.

To test: call your business number from another phone; the agent should answer. Some carrier plans block forwarding or charge for forwarded minutes; check with your carrier if a code doesn't work.""",
    },
    {
        "slug": "number-rotation-and-warmup", "category": "phone_numbers", "title": "Rotate caller numbers and warm up new numbers",
        "summary": "Spread calls across several numbers, cap calls per number per day, and dial slowly from fresh numbers.",
        "body": """In a campaign's Calling rules:

- Rotate caller numbers: spread calls across the numbers you pick (at least two active numbers) so contacts don't see the same caller ID every time. Off: every call comes from the agent's number or your account default. Rotation doesn't guarantee removing spam labels.
- If we call them again (a retry), use: the same number or a different one from the pool.
- Most calls per number per day: a number that reaches it sits out until it's under again.
- Warm-up: dials slowly with pauses so a fresh number doesn't get labeled as spam. At the default settings that's roughly 12 to 20 calls an hour with a 15-minute rest every 10 calls. Loosen the gaps as the number builds history.

A number whose pickups fall well below your other numbers (likely labeled spam) rests for 3 days on its own. See Phone Numbers for each number's pickup rate.""",
    },
    {
        "slug": "phone-number-health", "category": "phone_numbers", "title": "Phone number pickup rates and resting numbers",
        "summary": "Phone Numbers compares your caller numbers over the last 7 days. Low-pickup numbers rest for 3 days.",
        "body": """Phone Numbers shows how each caller number performs over the last 7 days: dials, pickups and pickup rate (answered calls divided by dials).

If a number's pickups fall well below your other numbers, it's probably labeled spam by carriers. BlackSync rests it automatically for 3 days so campaigns use your other numbers meanwhile.

To keep pickup rates healthy: use several numbers with rotation, warm up new numbers, keep calls per number per day reasonable, call people who expect to hear from you and honor do-not-call requests.""",
    },
    {
        "slug": "retries-and-multiple-numbers", "category": "outbound_campaigns", "title": "Retries, contacts with several numbers and call limits",
        "summary": "Set a retry schedule, try each of a contact's numbers, and cap calls per contact across campaigns.",
        "body": """In a campaign's Calling rules → Automatic retries, set when to redial people who don't pick up (always inside calling hours). Anyone who answers is never called again by that campaign.

For contacts with more than one number, turn on calling each number in order before the next retry; it stops as soon as the person is reached. Going through all of a contact's numbers counts as one try. Numbers marked wrong, disconnected or do-not-call are skipped. You can also set tries on each number and minutes between tries.

Account-wide cap: Account → Calling limits → Most calls per contact applies across every campaign and all of a contact's numbers, including retries. Leave it empty for no limit. Do-not-call numbers are never dialed from any campaign.

The campaign's time zone is the saved one, not your browser's. Save calling rules before starting or resuming calls.""",
    },
    {
        "slug": "contacts-page", "category": "outbound_campaigns", "title": "Contacts: import, organize and call",
        "summary": "Import from your CRM or a CSV, tag people, mark do-not-call and add them to campaigns or call them now.",
        "body": """Contacts holds everyone your agents can call. From there you can:

- Import from CRM, Import CSV, or Add contact one by one.
- Organize with tags and see where each person is in your pipeline and how long their last call was.
- Select people and add them to a campaign (or a new campaign), or call one right away.
- Mark people Do-Not-Call; they're never dialed from any campaign.

Columns from your CSV or CRM (like property address) become variables your agent can use, for example {{address}}.""",
    },
    {
        "slug": "import-from-crm-pipelines", "category": "crm_integrations", "title": "Import contacts from your CRM (pipelines, stages, tags)",
        "summary": "Pull people straight from your CRM by pipeline, stage, tag or view, no CSV needed.",
        "body": """Go to Contacts → Import from CRM (or the CRM's page under Integrations), pick the CRM and choose who to bring in. The filters depend on the CRM:

- GoHighLevel: a pipeline, then any of its stages (no stage picked means everyone open in the whole pipeline), and tags.
- Follow Up Boss: stages, tags, ponds and assigned agent.
- Close: pipeline and status, or a saved Smart View.
- HubSpot: owner.
- Pipedrive: saved filters, labels and owner.

You see a preview before importing, can skip people your CRM shows were already contacted, and can send them straight into a campaign. Automatic imports can keep pulling new matches on a schedule. Do-not-call and do-not-disturb contacts are flagged and never dialed.""",
    },
    {
        "slug": "crm-script-variables", "category": "crm_integrations", "title": "Use CRM fields in your agent's script",
        "summary": "{{variables}} in the script fill in from the contact's CRM fields, including custom fields, right before each call.",
        "body": """Write variables in your agent's script, like {{address}}, {{city}}, {{stage}} or {{assigned_agent}}. Right before each call, BlackSync pulls the contact's fields from your connected CRM and fills them in.

- Common names match automatically (for example {{address}}, {{price}}, {{source}}, {{agent_name}}).
- Custom fields work by their name, for example a custom field called Motivation fills {{motivation}}.
- To pick exactly which CRM field fills each variable, use Integrations → your CRM → Script variables.
- The agent also gets {{crm_context}}: recent notes and the contact's stage from the CRM.

Field filling works with Follow Up Boss, HubSpot, GoHighLevel, Lofty, Sierra Interactive and Cloze. Other CRMs still pass name, phone, email and company.""",
    },
    {
        "slug": "gohighlevel-setup", "category": "crm_integrations", "title": "GoHighLevel: connect and set up",
        "summary": "Connect a sub-account with a private integration token, then set stage moves, tags, notes, booking and auto-calls.",
        "body": """Connect: Integrations → GoHighLevel. Use a Private Integration token from your sub-account (Settings → Private Integrations) and your Location ID (Settings → Business Profile). Give the token these scopes: contacts read/write, locations read, custom fields read, users read, conversations read, conversation messages read and opportunities read/write. Calendars read access is needed for booking and no-shows.

Then, on the GoHighLevel page (everything is read live from your sub-account):
- What every call writes back: a note with the summary, outcome and recording link is always added. You can add the full transcript, create a task when someone asks for a callback, and add tags by call result. BlackSync also tags ai-meeting-booked, ai-callback, ai-transferred and ai-dnc automatically.
- Move the contact's opportunity to the stage that matches the call result.
- Calendar: agents check open times, book, confirm, reschedule and cancel in your GoHighLevel calendar during calls.
- Call when a deal enters a stage: no workflow needed. Only deals that move into the stage after you turn it on are called, once per move, inside local calling hours. DND and do-not-call contacts are skipped.
- Calls from GHL workflows: for appointment reminders, no-shows and form fills, add a webhook action in GHL → Automation using your BlackSync API key.

Import people by pipeline, stage or tag from Contacts → Import from CRM, and use any GoHighLevel field (including custom fields) as a script variable.""",
    },
    {
        "slug": "radar-automations", "category": "crm_integrations", "title": "Radar automations and the CRM Assistant",
        "summary": "Describe a workflow in chat, review the rule, and decide when it runs after calls.",
        "body": """On the Radar page, the CRM Assistant turns a request into an automation rule. Describe the workflow, review the rule, then activate it.

- Rules run when a phone call finishes. Only calls started after activation run automatically; browser tests are excluded.
- A rule can route a contact to an agent, a campaign, a pond or a CRM deal stage, based on things like a clear name confirmation, a named voicemail, an outcome or an extracted answer.
- Preview matches before saving. To apply a rule to past calls, save and activate it first.
- Do-not-call contacts are excluded, and routing never launches another call.
- The assistant can also do one-time CRM requests from chat (for example find a contact or create a pipeline). Proposals expire after 30 minutes and only actions the CRM supports are offered.

Only account owners and admins can use Radar.""",
    },
    {
        "slug": "lead-finder-bulk", "category": "getting_started", "title": "Lead Finder: bulk lookups from a CSV",
        "summary": "Upload up to 1,000 addresses, review the cost, then save the owners found to Contacts.",
        "body": """In Lead Finder you can look up one address (paste a full address and the fields fill in) or upload a CSV for a bulk lookup.

Bulk CSV columns: Address, City, State, Zip, or one Full Address column. Up to 1,000 rows; other columns are ignored. Nothing is looked up until you review the cost and press Start. Addresses you already looked up are free. When it's done, save the owners found to Contacts.

You only pay when an owner is found, from your lookup balance (Billing & Usage → Lookups). Lead Finder is available on real-estate accounts; if it says it isn't enabled, contact support.""",
    },
    {
        "slug": "connect-chatgpt-or-claude", "category": "crm_integrations", "title": "Use BlackSync from ChatGPT or Claude",
        "summary": "Add the BlackSync connector (https://blacksync.si/api/mcp) to manage your account from a chat.",
        "body": """You can connect your BlackSync account to ChatGPT or Claude to set up your account, build and edit agents, add knowledge and contacts, run campaigns, place test calls and review call results from a chat.

Server URL: https://blacksync.si/api/mcp

- ChatGPT: Settings → Apps & Connectors (turn on Developer mode under Advanced if your plan asks), create a connector named BlackSync with the server URL and OAuth authentication, sign in to BlackSync and click Allow.
- Claude: Settings → Connectors → Add custom connector, name it BlackSync, paste the server URL, Connect, sign in and Allow.

The assistant acts as you, with your permissions, and asks before placing calls or starting campaigns. See or remove connected assistants under Integrations. Full guide: blacksync.si/connect/help""",
    },
    {
        "slug": "api-keys-webhooks-zapier", "category": "crm_integrations", "title": "API keys, webhooks and Zapier",
        "summary": "Create API keys to add contacts and start calls; send booked meetings anywhere with webhooks.",
        "body": """Under Integrations (account owners and admins):

- API keys: create a key to add contacts, start calls and read results programmatically. You see the key only once, so store it somewhere safe. API docs are in the sidebar.
- Webhooks: paste a URL from Zapier, Make, n8n or your app to receive events such as new meetings.
- Zapier: start a Zap with Webhooks by Zapier → Catch Hook and paste its URL into BlackSync to send booked meetings to your CRM, Slack or calendar.

Webhooks and the API are included from the Teams plan.""",
    },
    {
        "slug": "texting-follow-ups", "category": "phone_numbers", "title": "Texting and follow-up texts",
        "summary": "Connect a texting number, let agents text during calls, and automate texts after calls or missed calls.",
        "body": """Set up texting under Phone Numbers → Texting with a number from your texting provider that's set up for texting.

Then:
- Agents can text during calls (for example a listing link or right after booking). You describe when, and the agent tells the caller it's texting them.
- Texting automations send follow-ups, for example a "sorry I missed you" text when nobody picks up or a confirmation after a booking. Options include stopping remaining texts when they reply and sending only once per contact.
- Conversations show replies, texts agents sent and one-off blasts.

Texting rules for your country still apply; only text people who expect to hear from you.""",
    },
    {
        "slug": "track-desk", "category": "getting_started", "title": "Track Desk (freight check calls)",
        "summary": "For freight brokers: AI calls or texts drivers for location, loaded status and ETA and flags late loads.",
        "body": """Track Desk is for freight brokers. The AI calls or texts your drivers for location, loaded status and ETA on every load, and you only hear about the exceptions (like late loads).

Turn it on under Account → Features → Track Desk; it then appears in the sidebar with a board, import, alerts, stats and settings.""",
    },
    {
        "slug": "do-not-call-and-opt-outs", "category": "outbound_campaigns", "title": "Do-not-call and opt-outs",
        "summary": "People who ask not to be called are marked do-not-call and never dialed again from any campaign.",
        "body": """When someone asks not to be called, the agent ends politely and marks them do-not-call. Do-not-call contacts are never dialed from any campaign, including retries on their other numbers.

You can also mark people do-not-call yourself in Contacts. If your CRM marks someone do-not-call or do-not-disturb, BlackSync skips them on import and calling, and can mark people do-not-call in your CRM after a call.

If someone was marked do-not-call by mistake, you can change it on their contact.""",
    },
    {
        "slug": "sparky", "category": "getting_started", "title": "What is Sparky?",
        "summary": "Sparky is BlackSync's in-app AI assistant. It's in early access and not open to all accounts yet.",
        "body": """Sparky is an AI assistant inside BlackSync that can help with your account from a chat. It's in early access and isn't available on all accounts yet. If you don't see Sparky in your sidebar, it isn't on for your account.

To manage your account from a chat today, you can connect BlackSync to ChatGPT or Claude (see "Use BlackSync from ChatGPT or Claude").""",
    },
]

# Updated copies of first-generation articles. Unedited help centers get these (see kb_seed.seed).
UPDATED: dict[str, dict] = {
    "connect-your-crm": {
        "summary": "Integrations → pick your CRM → Connect. Calls are logged back automatically.",
        "body": """Go to Integrations and choose your CRM. Supported CRMs include Follow Up Boss, GoHighLevel, HubSpot, Close, Pipedrive, Salesforce, Zoho CRM, Attio, Lofty, BoldTrail / kvCORE, Sierra Interactive, Brivity, Cloze, Apollo, Total Expert, Oracle Sales and Intapp DealCloud, plus Google Sheets and Slack notifications. Press Connect and either sign in or paste your API key.

Once connected, open the integration's setup page to choose what's sent back after calls (summaries, outcomes, which calls), import contacts to call, set up automatic imports, fill script variables from CRM fields, and optionally create an AI calling pipeline in the CRM. What's available depends on the CRM. CRM integrations are included from the Growth plan.

Don't see your CRM? BlackSync has an API and webhooks that connect to almost anything, and the team can help set it up.""",
    },
    "radar": {
        "summary": "Radar scans your connected CRM for the people worth calling right now and hands them to an agent.",
        "body": """Radar reads your connected CRM and finds who to call now: your newest leads nobody has touched, old leads worth digging up, people who went quiet and more. Pick people (or select all shown) and hand them to an agent or add them to an existing campaign.

Scans: Quick scan checks your newest 50 leads in seconds, Dig old leads starts from your oldest contacts, and Full scan reads recent activity with call history. A scan reads up to 500 contacts at a time. What Radar can see (calls, texts, stages) depends on the CRM.

Only account owners and admins can run Radar. It's included from the Growth plan; without it you'll see an interactive preview.""",
    },
}
