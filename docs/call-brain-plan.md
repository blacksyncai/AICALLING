# Call brain plan: one smart core instead of per-agent prompt fixes

Status: plan only. Nothing here is built yet, and no live agent, campaign or account was changed while writing it.

## Why

Every call review today ends in edits to one agent's script. The same problems come back on the next agent, because the fix lived in one prompt. Recent examples:

- Owners asked "what is [the abbreviation]?" (or misheard it). The agent had no answer, because nothing tells it what the client's abbreviation stands for.
- Owners said yes to selling in 6 to 12 months, got a three-part question, then silence and a hang-up. No callback time was locked and the client wasn't told.
- Receptionists, holds and recordings were mishandled until the platform-level fixes of Dec 23 (4ece171, ab8fadc, 6ed294f).

The goal: write call behaviour once, in layers, so a fix made for one call improves every agent on every account.

## How a prompt is built today (real code)

`app/agent/runtime.py` `build_instructions(cfg, variables, channel, call_type)` builds the system prompt in this order:

1. `conversation_rules(cfg)`: built-in talk rules for every agent (screeners, one question at a time, no restarting the intro, honesty about being an AI).
2. `outbound_call_handling(cfg)`: "WHO PICKED UP" block for outbound phone calls (front desks, phone menus, holds, names that sound close). Added in ab8fadc.
3. `# YOUR ROLE AND SCRIPT`: the agent's own `system_prompt`.
4. `guardrails(cfg)`, `_tools_block(cfg, channel)`, expressions, callback brief, language.
5. `split_knowledge(agent.knowledge_base)`: owner instructions plus `# BUSINESS REFERENCE`.
6. Contact details, CRM notes, dates.

Behaviour that is already in code (`backend/agent_worker.py`): voicemail and answering-machine detection, call screeners, holds and recorded announcements, waiting out half sentences, the silence check-in, the speech guard (`app/agent/speech_guard.py`) and the transfer guard.

Other pieces the plan builds on:

- `app/agent/runtime.py` `agent_to_runtime(agent)`: the per-call config. `business_name` comes from `agent.builder["business_name"]`, and `transfer_number` from the agent row.
- `app/models/builder.py` `BusinessProfile`: one per account. Holds name, industry, website, description and `knowledge` sections from the website scan (`app/services/website.py` `crawl` and `extract_facts`).
- `app/models/playbook.py` and `app/services/playbooks.py`: an admin-only library of proven scripts (`app/agent/playbooks/*.txt`: real estate SDR, expireds, FSBO, equipment finance). Today these are only used by the agent generator when it writes a new script. They are not used on live calls.
- `app/agent/catalog.py` `INDUSTRIES`: the verticals customers pick in the builder.
- `app/agent/tools.py` and `end_call(outcome)`: outcomes are chosen by the model. Callback time is not a structured field anywhere.
- `app/services/call_alerts.py`: emails the client after calls whose outcome matches their alert settings.
- `app/services/callbacks.py`: recognizes inbound callbacks and holds redials. It doesn't schedule outbound callbacks.
- `app/services/call_review.py`: the nightly admin review. It flags problem calls per call; it doesn't group them or propose fixes.
- `app/services/suppression.py` `dial_block`: do-not-call list and an account-level `max_dials_per_contact` cap. `Campaign.max_attempts` and `retry_schedule` handle retries. `runtime.carrier_intercept` spots dead numbers after a dial.

## The five layers

### 1. Core brain (every agent, every account)

What: one shared section that answers the questions every cold call gets, plus the call mechanics that already live in code.

- Identity questions, each with a rule that draws on the fact card (layer 3):
  - "Who is this?": persona name and company in one line.
  - "What's [short name]?": the full name plus one line on what they do ("ACI is Acme Capital Investments, we buy houses for cash in the area").
  - "How did you get my number?": only the source on the card. If there is none, a true general line ("We reach out to owners in the area from public records") and back to the point.
  - "Are you a robot?": honest yes, as today.
  - "Is this a scam?" or "Why are you calling me?": who, why, and an easy way out.
- Mechanics stay in code (holds, voicemail, talk-over, screeners). The prompt only describes them in one line each, so the model and the code agree.

Where: `app/agent/runtime.py`. Rename and merge `conversation_rules` plus `outbound_call_handling` into a `core_brain(cfg, card)` function with sections: identity, listening, who picked up, ending well. Add a version constant (`CORE_VERSION`) logged on every call (`configurable_agent_started` in `agent_worker.py`) so call reviews can tell which brain a call ran on.

Changes for existing agents: none to their scripts. Their scripts keep running in `# YOUR ROLE AND SCRIPT`. Lines in old scripts that duplicate the core become harmless repetition. A one-off admin report can list scripts that contradict the core, for a person to tidy.

### 2. Vertical playbooks (on live calls, not just at generation time)

What: a short live playbook per call type. Each one defines:

- the goal of the call and what counts as success;
- what a "yes" means (for a seller: open to an offer now, or selling within 12 months);
- the 5 to 10 common objections with a good short answer;
- the qualifying questions, asked one at a time, and which ones may be skipped;
- what to do on a soft yes ("maybe next year"): lock a callback time (layer 5), never a three-part question.

First set:

- Real estate sellers: expired listings, FSBO, probate and inherited, cash offer, tired landlord.
- Real estate buyers.
- Equipment dealers (dealer outreach for financing).
- Home services (inbound and outbound appointment setting).

Where:

- New table `live_playbooks` (or reuse `Playbook` with a new `kind = "live"` column and a `PlaybookVersion` row per edit; the versioning already exists). Seed from `app/agent/playbooks/` text, rewritten into the short structured form above.
- New column `agents.playbook_slug` (nullable). The builder sets it from the chosen industry and goal (`app/routers/agent_builder.py`). Existing agents are matched once by an admin script using `builder["industry"]` and the script text, and every match is shown to an admin before it's saved.
- `agent_to_runtime` adds `cfg["playbook"]` (the rendered text). `build_instructions` inserts `# PLAYBOOK` between the core and the agent's script.
- Admin page to edit a playbook, with version history and a "calls on this playbook in the last 7 days" count.

Precedence: core > playbook > agent script for call mechanics and honesty; the agent script wins for wording, offer details and its own flow. This is written once in the core text.

### 3. Client fact card (per account, per agent override)

What: a short structured card the agent can quote from:

- company legal name, the name callers hear, and what any abbreviation stands for (ACI = Acme Capital Investments) plus how it's said aloud;
- what they do, in one sentence;
- who is calling (persona name, role);
- service area;
- how the contact was found (allowed wording), if the client gives one;
- transfer number and hours;
- allowed claims (licensed, years in business, "we close in 7 days") and forbidden claims;
- spoken name for phone menus and AI front desks (the open item from Dec 23).

Where:

- New JSON column `business_profiles.fact_card`, plus `agents.fact_card_overrides` for multi-brand accounts.
- Auto-build: a new step after `extract_facts` in `app/services/website.py` that fills the card from the scan and the profile, marking every guessed field `needs_review` (the knowledge items already carry that flag).
- `agent_to_runtime` merges account card and agent overrides into `cfg["fact_card"]`. `build_instructions` renders it as `# WHO YOU REPRESENT` right after the core, before the script.
- UI: a "Fact card" panel on the business profile page and in the agent editor, with the missing fields highlighted (no transfer number, no abbreviation meaning).
- Launch check: the agent editor and `launch_agent` warn (not block) when the card is missing the company meaning, who's calling or the transfer number.

Migration: run the auto-build for every account with a profile, with `needs_review` on everything. Agents keep working without a card; the core falls back to `business_name`.

### 4. Safe fallback

What: when a question isn't covered by the card or the reference, the agent gives a true general answer and moves on ("Gotcha. We're a local investment firm that buys houses. I can have someone send you the details."). It never invents specifics: numbers, dates, licences, names, prices, past conversations.

Where:

- Core text: one rule plus three examples (company question, price question, "where did you get my info").
- Fact card: an optional `general_line` field written by the client ("We're an investment firm that buys homes as-is"). Auto-filled from the scan.
- Code backstop: a post-call check in `app/services/call_review.py` that flags replies with numbers, money amounts or proper names that appear nowhere in the prompt or the transcript, so invented specifics show up in the nightly review.

### 5. Key moments handled in code

What: the important results don't depend on the model remembering to do the right thing.

- **Any yes or "call me later" locks a callback.** A new tool `schedule_callback(when, note)` offered on every outbound call. When it's used, the platform:
  - saves `leads.next_attempt_at` (field exists) and a new `call_logs.callback_at` field;
  - sets the outcome to `callback` or `qualified`;
  - sends the client alert (`call_alerts.enqueue`) immediately, whatever the account's outcome filters;
  - holds other campaign retries until that time (same mechanism as `callbacks.hold_redials`).
  
  The core tells the agent: on a soft yes, offer one simple choice ("Would a call in March work, or later in the spring?") and use the tool. Never ask a three-part question. A code-side check at call end: if the transcript has a yes or a time and the tool wasn't used, set the callback from the analysis (`app/services/llm.py` `analyze_call` already extracts `callback_preference` for some agents; make it a standard field for all).
- **Wrong person:** one line, ask once who handles it, save any name or number given to the contact notes, end with `wrong_number`.
- **Do-not-call:** already in the core text; add a code-side catch so any "don't call me", "take me off your list" phrase in the transcript forces `do_not_call` and `suppression.suppress_number`, even if the model chose another outcome.
- **Hostile or abusive callers:** one calm line, then end. Code side: never retry the contact in this campaign.

Where: `app/agent/tools.py` (new tool), `agent_worker.py` (tool wiring, end-of-call check), `app/models/call_log.py` (`callback_at`), `app/services/call_alerts.py` (forced alert), the campaign dialer (respect `next_attempt_at` from a callback).

## Also in scope as notes (not built in the first pass)

### Nightly learning loop

Extend `app/services/call_review.py`:

1. Group the night's flagged calls across all accounts by problem (unanswered identity question, talk-over, missed callback, invented detail, early hang-up).
2. For each group above a threshold, draft a change to the core or to one playbook (never to a single agent), with 3 example calls and the expected effect.
3. Show the drafts on the admin review page. Nothing ships without an admin's OK. An approved change becomes a new core or playbook version, so it can be rolled back.

### List hygiene before dialing

- Number validation on import (line type, disconnected, landline vs mobile) using the carrier lookup we already pay for. Mark dead numbers before they're dialed instead of after (`carrier_intercept`).
- Entity filtering: flag contacts whose name looks like a trust, LLC, estate or bank, and either skip them or route them to a separate campaign that asks for the trustee or manager.
- Attempt cap: default 3 dials per contact across all campaigns (`org.max_dials_per_contact` exists, but is unset for most accounts). Show the cap in the campaign editor.

## Order and rough size

1. **Fact card + identity answers + safe fallback** (layers 3, 4, part of 1). Biggest win for the least work: it would have fixed the "what is [the abbreviation]?" calls. About 2 to 3 days.
2. **Callback locking in code** (layer 5, first bullet), plus the forced do-not-call catch. About 2 days.
3. **Core brain merge and versioning** (layer 1). About 1 day.
4. **Live playbooks**, starting with real estate sellers and equipment dealers, then matching existing agents (layer 2). About 3 to 4 days.
5. **List hygiene** (validation, entity filter, cap default). About 2 days.
6. **Nightly learning loop.** About 3 days.

Each step ships behind a per-account switch first, is tried on test numbers only, then turned on for one account with an admin's OK, then for everyone.

## Risks

- **Prompt length and speed.** Core + playbook + card adds text to every call. Keep the core under about 1,200 words and each playbook under about 400, and keep them at the top so provider prompt caching covers them.
- **Conflicts with existing scripts.** Old scripts may say the opposite of the core (for example, always pitching to receptionists). The precedence rule handles most of it; the one-off contradiction report covers the rest.
- **Wrong auto-filled facts.** A scan can guess wrong. Every auto-filled card field is marked for review, and the warning shows until a person confirms it.
- **Over-eager callbacks.** Locking a callback on a weak "maybe" fills the client's queue with poor leads. The tool records the exact quote, and the client alert shows it.
- **One change hits everyone.** A bad core edit affects every account at once. Versioning, test calls on test numbers, the per-account switch and a rollback to the previous version reduce that risk.
- **Model differences.** Rules followed well by one model can be ignored by another (the fast default model vs others). Test each layer on the two most used models before turning it on.
