"use client";

import { ArrowLeft, KeyRound } from "lucide-react";
import Link from "next/link";
import { useEffect, useState, type ReactNode } from "react";
import { CopyButton } from "@/components/integrations/shared";
import { Card, PageHeader } from "@/components/ui";
import { cn } from "@/lib/utils";

/** Customer-facing docs for the public API (v1), webhooks and n8n / Zapier. Keep in step with docs/public-api.md. */

const SECTIONS = [
  ["start", "Get started"],
  ["endpoints", "Endpoints"],
  ["contacts", "Contacts and variables"],
  ["calls", "Calls"],
  ["lookups", "Lead Finder (owner lookup)"],
  ["webhooks", "Webhooks"],
  ["nocode", "n8n and Zapier"],
  ["errors", "Errors"],
] as const;

function Code({ lang, children }: { lang: string; children: string }) {
  return (
    <div className="relative my-3 overflow-hidden rounded-xl bg-zinc-950">
      <div className="flex items-center justify-between border-b border-white/10 px-3 py-1.5 text-[11px] uppercase tracking-wide text-zinc-400">
        {lang}
        <CopyButton text={children} dark />
      </div>
      <pre className="overflow-x-auto p-3 text-[12.5px] leading-relaxed text-zinc-100"><code>{children}</code></pre>
    </div>
  );
}

function Section({ id, title, children }: { id: string; title: string; children: ReactNode }) {
  return (
    <Card id={id} className="scroll-mt-6 p-5 text-sm leading-relaxed text-zinc-700 sm:p-6">
      <h2 className="mb-3 text-lg font-semibold text-zinc-900">{title}</h2>
      {children}
    </Card>
  );
}

const H3 = ({ children }: { children: ReactNode }) => <h3 className="mb-1 mt-5 font-semibold text-zinc-900">{children}</h3>;
const C = ({ children }: { children: ReactNode }) => <code className="rounded bg-zinc-100 px-1 py-0.5 text-[12.5px] text-zinc-800">{children}</code>;

function Table({ rows, head }: { head: string[]; rows: ReactNode[][] }) {
  return (
    <div className="my-3 overflow-x-auto rounded-xl border border-zinc-200">
      <table className="w-full text-left text-[13px]">
        <thead className="bg-zinc-50 text-xs text-zinc-500">
          <tr>{head.map((h) => <th key={h} className="px-3 py-2 font-medium">{h}</th>)}</tr>
        </thead>
        <tbody className="divide-y divide-zinc-100">
          {rows.map((r, i) => (
            <tr key={i}>{r.map((cell, j) => <td key={j} className={cn("px-3 py-2 align-top", j === 0 && "whitespace-nowrap")}>{cell}</td>)}</tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export default function ApiDocsPage() {
  const [base, setBase] = useState("https://blacksync.si");
  useEffect(() => setBase(window.location.origin), []);
  const api = `${base}/api/v1`;

  return (
    <div className="mx-auto max-w-5xl">
      <Link href="/integrations" className="mb-3 inline-flex items-center gap-1.5 text-sm text-zinc-500 hover:text-zinc-800">
        <ArrowLeft className="h-4 w-4" /> Integrations
      </Link>
      <PageHeader title="API docs" description="Add contacts, start calls, look up property owners and get results back in your own apps, n8n or Zapier." />

      <nav className="mb-5 flex flex-wrap gap-2" aria-label="Sections">
        {SECTIONS.map(([id, label]) => (
          <a key={id} href={`#${id}`} className="rounded-full border border-zinc-200 bg-white px-3 py-1 text-xs font-medium text-zinc-700 hover:border-zinc-300">
            {label}
          </a>
        ))}
      </nav>

      <div className="flex flex-col gap-5">
        <Section id="start" title="Get started">
          <ol className="list-decimal space-y-1.5 pl-5">
            <li>
              Create a key on <Link href="/integrations" className="font-medium text-brand-700">Integrations → API keys</Link>.
              It&apos;s shown once; keep it private, like a password.
            </li>
            <li>Send it on every request. A key only works in its own account.</li>
          </ol>
          <Code lang="curl">{`curl ${api}/me \\
  -H "Authorization: Bearer bsk_your_key"`}</Code>
          <Code lang="javascript">{`const BLACKSYNC = "${api}";
const headers = { Authorization: "Bearer " + process.env.BLACKSYNC_KEY, "Content-Type": "application/json" };

const me = await fetch(BLACKSYNC + "/me", { headers }).then((r) => r.json());
// { account_id, account_name, credits_balance, unlimited_credits }`}</Code>
        </Section>

        <Section id="endpoints" title="Endpoints">
          <p>
            Base URL <C>{api}</C>. Request and response bodies are JSON.
          </p>
          <Table
            head={["Method", "Path", "What it does"]}
            rows={[
              ["GET", "/me", "Check a key; the account and its credit balance"],
              ["GET", "/agents", "Your agents (id, name, status)"],
              ["GET", "/campaigns", "Your campaigns (id, name, status)"],
              ["GET", "/contacts?limit=&cursor=&phone=", "Contacts, newest first, up to 500 a page; see paging below"],
              ["POST", "/contacts", "Add a contact, or update the one with that phone number"],
              ["GET", "/contacts/{id}", "One contact"],
              ["PATCH", "/contacts/{id}", "Change a contact (send only what changes)"],
              ["DELETE", "/contacts/{id}", "Remove a contact (its calls stay in call history)"],
              ["POST", "/calls", "Have an agent call a contact or a number now"],
              ["GET", "/calls?limit=", "Recent calls with outcome and summary"],
              ["GET", "/calls/{id}", "One call, with transcript and collected details"],
              ["POST", "/skip-trace", "Look up a property's owner (Lead Finder)"],
              ["GET", "/skip-trace/{id}", "A lookup you already ran (free)"],
              ["POST", "/skip-trace/batch", "Look up many addresses in the background"],
              ["GET", "/skip-trace/batch/{id}", "Batch progress and results"],
            ]}
          />
        </Section>

        <Section id="contacts" title="Contacts and variables">
          <p>
            <b>Variables</b> are your own fields for each contact. The agent can say them using <C>{"{{name}}"}</C> in its
            script, for example <C>{"{{loan_amount}}"}</C>.
          </p>
          <ul className="mt-2 list-disc space-y-1 pl-5">
            <li>Names are stored lowercase with spaces as underscores: <C>Loan Amount</C> → <C>loan_amount</C>.</li>
            <li>Values are stored as text (up to 500 characters); numbers and true/false are fine.</li>
            <li>Sent variables merge into the contact&apos;s current ones. An empty value (<C>&quot;&quot;</C> or <C>null</C>) removes one.</li>
            <li>Responses return them as <C>custom_fields</C>; <C>custom_fields</C> is accepted on requests too.</li>
          </ul>

          <H3>List and page through contacts</H3>
          <p>
            <C>GET /contacts</C> returns the newest first, with <C>limit</C> up to 500 (default 50). Each page has <C>total</C>,{" "}
            <C>has_more</C>, <C>next_cursor</C> and a ready-made <C>next</C> link: keep following <C>next</C> until{" "}
            <C>has_more</C> is false. The cursor doesn&apos;t skip or repeat contacts when new ones arrive meanwhile;{" "}
            <C>offset</C> works too, but pages can shift.
          </p>
          <Code lang="javascript">{`let url = BLACKSYNC + "/contacts?limit=500";
const all = [];
while (url) {
  const page = await fetch(url, { headers }).then((r) => r.json());
  all.push(...page.contacts);
  url = page.has_more ? page.next : null;
}`}</Code>

          <H3>Add or update by phone</H3>
          <p>
            <C>POST /contacts</C> only needs <C>phone</C>, in any common format. If that number is already a contact in
            your account, the contact is <b>updated, not duplicated</b>:
          </p>
          <ul className="mt-2 list-disc space-y-1 pl-5">
            <li>Fields you fill in replace the old ones; blank or missing fields keep what&apos;s there.</li>
            <li>Tags and variables merge. <C>campaign_id</C> moves the contact into that campaign. The pipeline status isn&apos;t changed.</li>
            <li>The reply is <C>200</C> with <C>&quot;created&quot;: false</C>. A new contact is <C>201</C> with <C>&quot;created&quot;: true</C>.</li>
            <li>Send <C>&quot;upsert&quot;: false</C> to always create a new contact.</li>
            <li>Add <C>call_with_agent_id</C> to have that agent call them right away (uses calling credits).</li>
          </ul>
          <Code lang="curl">{`curl -X POST ${api}/contacts \\
  -H "Authorization: Bearer bsk_your_key" -H "Content-Type: application/json" \\
  -d '{
    "phone": "(415) 555-0142",
    "name": "Dana Lee",
    "email": "dana@example.com",
    "tags": ["web-form"],
    "campaign_id": "CAMPAIGN_ID",
    "variables": { "loan_amount": 250000, "city": "Austin" }
  }'`}</Code>
          <Code lang="javascript">{`const res = await fetch(BLACKSYNC + "/contacts", {
  method: "POST",
  headers,
  body: JSON.stringify({
    phone: "+14155550142",
    name: "Dana Lee",
    variables: { loan_amount: 250000, city: "Austin" },
  }),
});
const contact = await res.json();
// res.status 201 + contact.created === true  → new contact
// res.status 200 + contact.created === false → existing contact updated`}</Code>

          <H3>Change or remove a contact</H3>
          <p>
            <C>PATCH /contacts/{"{id}"}</C> takes any of: <C>name</C>, <C>phone</C>, <C>email</C>, <C>company</C>, <C>role</C>,{" "}
            <C>notes</C>, <C>status</C> (a pipeline status such as <C>interested</C>, <C>callback</C>, <C>meeting_booked</C>),{" "}
            <C>tags</C> (replaces the list), <C>campaign_id</C> (<C>null</C> takes them out), <C>do_not_call</C> and{" "}
            <C>variables</C> (merge). <C>DELETE</C> removes the contact; its calls stay in call history.
          </p>
          <Code lang="curl">{`curl -X PATCH ${api}/contacts/CONTACT_ID \\
  -H "Authorization: Bearer bsk_your_key" -H "Content-Type: application/json" \\
  -d '{ "do_not_call": true, "variables": { "city": "Dallas", "loan_amount": "" } }'

curl -X DELETE ${api}/contacts/CONTACT_ID -H "Authorization: Bearer bsk_your_key"`}</Code>
        </Section>

        <Section id="calls" title="Calls">
          <p>
            <C>POST /calls</C> has an agent call a saved contact (<C>contact_id</C>) or any number (<C>to_phone</C>) now. It
            uses calling credits; with too few you get <C>402</C> and nothing is dialed.
          </p>
          <Code lang="javascript">{`const call = await fetch(BLACKSYNC + "/calls", {
  method: "POST",
  headers,
  body: JSON.stringify({ agent_id: "AGENT_ID", contact_id: "CONTACT_ID" }),
}).then((r) => r.json());
// { call_id, status, to_phone } — the result arrives by webhook (call.completed) or GET /calls/{call_id}`}</Code>
        </Section>

        <Section id="lookups" title="Lead Finder (owner lookup)">
          <p>
            Find a property owner&apos;s name, mailing address, phones (mobile or landline, with a Do Not Call flag) and emails.
            Same lookups and pricing as Lead Finder in the app:
          </p>
          <ul className="mt-2 list-disc space-y-1 pl-5">
            <li>Each match uses your free daily lookups first, then prepaid lookup credits, then your lookup balance.</li>
            <li>No match is free, and an address you looked up before comes back free.</li>
            <li>
              Paid lookups need your OK on the price: send <C>max_price_cents</C>, the most you accept per lookup. Without it,
              or if today&apos;s price is higher, you get <C>402</C> with <C>&quot;code&quot;: &quot;confirm_price&quot;</C> and{" "}
              <C>price_cents</C>, and nothing is charged.
            </li>
          </ul>
          <Code lang="curl">{`curl -X POST ${api}/skip-trace \\
  -H "Authorization: Bearer bsk_your_key" -H "Content-Type: application/json" \\
  -d '{ "address": "123 Main St, Erie, PA 16503", "max_price_cents": 15 }'`}</Code>
          <Code lang="javascript">{`const r = await fetch(BLACKSYNC + "/skip-trace", {
  method: "POST",
  headers,
  body: JSON.stringify({ street: "123 Main St", city: "Erie", state: "PA", zip: "16503", max_price_cents: 15 }),
});
const found = await r.json();
// { id, found, owner: { name, mailing_address }, phones: [{ number, type, dnc }], emails, cached, account }
// Save the owner as a contact: POST /contacts with found.phones[0].number`}</Code>
          <p>
            For many addresses, <C>POST /skip-trace/batch</C> with <C>{"{ \"addresses\": [...], \"max_price_cents\": 15 }"}</C>, then
            poll <C>GET /skip-trace/batch/{"{id}"}</C> until <C>status</C> is <C>done</C>.
          </p>
        </Section>

        <Section id="webhooks" title="Webhooks">
          <p>
            Add a URL on <Link href="/integrations" className="font-medium text-brand-700">Integrations → Webhooks</Link> and pick
            its events. <b>Send test</b> posts a sample event to that URL only.
          </p>
          <Table
            head={["Event", "When"]}
            rows={[
              [<C key="a">call.completed</C>, "Every finished call: direction, caller number, outcome, summary, transcript, sentiment, collected details, contact, agent, campaign"],
              [<C key="b">meeting.booked</C>, "A call booked a meeting (meeting_time, meeting_link)"],
              [<C key="c">contact.qualified</C>, "A call ended with the person interested, qualified, booked or transferred"],
              [<C key="d">contact.created</C>, "A contact was added (import, form, API)"],
            ]}
          />
          <Code lang="json">{`{
  "id": "evt_5f1c…",
  "event": "contact.qualified",
  "created_at": "2026-12-22T22:30:00Z",
  "data": { "call_id": "…", "outcome": "interested", "summary": "…",
            "contact": { "id": "…", "name": "Dana Lee", "phone": "+14155550142" },
            "agent_name": "…", "campaign_id": "…", "extracted_data": { … } }
}`}</Code>
          <H3>Check the signature</H3>
          <p>
            Each request has <C>X-BlackSync-Signature: sha256=…</C>, an HMAC-SHA256 of the raw body with the webhook&apos;s
            secret (<C>whsec_…</C>). Reject anything that doesn&apos;t match.
          </p>
          <Code lang="javascript">{`import crypto from "node:crypto";

function isFromBlackSync(rawBody, signatureHeader, secret) {
  const expected = "sha256=" + crypto.createHmac("sha256", secret).update(rawBody).digest("hex");
  return signatureHeader?.length === expected.length &&
    crypto.timingSafeEqual(Buffer.from(signatureHeader), Buffer.from(expected));
}`}</Code>
          <H3>Retries</H3>
          <p>
            Answer with any 2xx within 10 seconds. A timeout, network error, <C>429</C> or <C>5xx</C> is retried after about 10
            seconds, 1 minute and 5 minutes. Other <C>4xx</C> answers aren&apos;t retried. Every attempt carries the same event id
            in <C>X-BlackSync-Delivery</C> (and <C>X-BlackSync-Attempt</C>), so skip ids you&apos;ve already handled.
          </p>
        </Section>

        <Section id="nocode" title="n8n and Zapier">
          <H3>Push leads in</H3>
          <ol className="list-decimal space-y-1.5 pl-5">
            <li>Trigger on your source (form, CRM, sheet row).</li>
            <li>
              n8n: an <b>HTTP Request</b> node, <C>POST {api}/contacts</C>, header <C>Authorization: Bearer bsk_…</C>, JSON body as
              above. Zapier: <b>Webhooks by Zapier → Custom Request</b> with the same.
            </li>
            <li>Put your extra columns under <C>variables</C>. Re-sending the same phone updates the contact, so retries and re-runs are safe.</li>
            <li>Add <C>campaign_id</C> to drop the lead into a running campaign, or <C>call_with_agent_id</C> to call now.</li>
          </ol>
          <H3>Get outcomes back</H3>
          <ol className="list-decimal space-y-1.5 pl-5">
            <li>n8n: a <b>Webhook</b> trigger node (POST). Zapier: <b>Webhooks by Zapier → Catch Hook</b>. Copy its URL.</li>
            <li>Add that URL on Integrations → Webhooks with <C>call.completed</C>, <C>contact.qualified</C> and/or <C>meeting.booked</C>, then press Send test.</li>
            <li>Route on <C>event</C> and <C>data.outcome</C>, and update your CRM or notify your team.</li>
          </ol>
          <H3>Skip trace from n8n</H3>
          <ol className="list-decimal space-y-1.5 pl-5">
            <li>HTTP Request: <C>POST {api}/skip-trace</C> with the address and your <C>max_price_cents</C>.</li>
            <li>If <C>found</C> is true, HTTP Request: <C>POST {api}/contacts</C> with the owner&apos;s name and first phone.</li>
            <li>Handle <C>402</C>: <C>confirm_price</C> means raise <C>max_price_cents</C> to the returned <C>price_cents</C>; other codes mean add funds.</li>
          </ol>
        </Section>

        <Section id="errors" title="Errors">
          <p>Errors return JSON with a readable <C>detail</C>.</p>
          <Table
            head={["Code", "Meaning"]}
            rows={[
              ["400", "Something in the request is wrong (bad phone number, unknown status, missing address)"],
              ["401", "Missing or wrong API key"],
              ["402", "Not enough credits or funds, or a lookup price to accept (see code and price_cents)"],
              ["404", "Not found in this account"],
              ["422", "The JSON doesn't match the shapes above"],
              ["429", "Too many requests; wait for Retry-After"],
            ]}
          />
          <p className="mt-3 flex items-center gap-2 text-xs text-zinc-500">
            <KeyRound className="h-3.5 w-3.5" /> Never put your API key in a web page or app that customers can open.
          </p>
        </Section>
      </div>
    </div>
  );
}
