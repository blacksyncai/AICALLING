"use client";

import { ArrowLeft, Megaphone, Plus, Send, Trash2, Workflow } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import useSWR from "swr";
import { useToast } from "@/components/toast";
import { Badge, Button, Card, CardHeader, Field, Input, Modal, Notice, Select, Tabs, Textarea } from "@/components/ui";
import { del, fetcher, patch, post } from "@/lib/api";
import { cn } from "@/lib/utils";

type Trigger = "during_call" | "after_call" | "no_answer";
type Step = { delay_minutes: number; body: string };

interface Automation {
  id: string;
  name: string;
  agent_id: string | null;
  agent_name: string;
  trigger: Trigger;
  outcomes: string[];
  when: string;
  steps: Step[];
  once_per_contact: boolean;
  stop_on_reply: boolean;
  enabled: boolean;
}

interface Blast {
  id: string;
  name: string;
  body: string;
  status: string;
  total: number;
  counts: Record<string, number>;
  created_at: string;
}

interface Overview {
  connected: boolean;
  provider: "twilio" | "telnyx" | null;
  from_number: string | null;
  reply_url: string | null;
  automations: Automation[];
  blasts: Blast[];
  agents: { id: string; name: string }[];
  variables: string[];
  unread: number;
}

interface Text {
  id: string;
  phone: string;
  contact_name: string;
  direction: "in" | "out";
  body: string;
  status: string;
  error: string | null;
  send_at: string | null;
  sent_at: string | null;
  source: string;
  created_at: string;
}

const TRIGGERS: { value: Trigger; label: string; hint: string }[] = [
  { value: "during_call", label: "During the call", hint: "The agent sends it while talking, when the moment you describe comes up." },
  { value: "after_call", label: "After the call", hint: "Sent once the call ends, for the results you pick." },
  { value: "no_answer", label: "When nobody picks up", hint: "No answer, voicemail or a call screener. Stops once they talk to the agent." },
];

const OUTCOMES: { value: string; label: string }[] = [
  { value: "meeting_booked", label: "Meeting booked" },
  { value: "interested", label: "Interested" },
  { value: "callback", label: "Wants a callback" },
  { value: "information_requested", label: "Asked for info" },
  { value: "potential_follow_up", label: "Maybe later" },
  { value: "no_decision", label: "No decision" },
  { value: "not_interested", label: "Not interested" },
  { value: "transferred", label: "Transferred" },
];

const STATUS_TONE: Record<string, "green" | "amber" | "red" | "gray" | "blue"> = {
  sent: "green",
  queued: "amber",
  failed: "red",
  cancelled: "gray",
  received: "blue",
};

function waitLabel(min: number) {
  if (!min) return "right away";
  if (min % 1440 === 0) return `${min / 1440} day${min === 1440 ? "" : "s"} later`;
  if (min % 60 === 0) return `${min / 60} hour${min === 60 ? "" : "s"} later`;
  return `${min} min later`;
}

function triggerLabel(t: Trigger) {
  return TRIGGERS.find((x) => x.value === t)?.label ?? t;
}

/** Texting automations, blasts and the text log. Shown under the texting connection once it's set up. */
export function TextAutomations() {
  const { data, mutate } = useSWR<Overview>("/api/texting", fetcher);
  const [tab, setTab] = useState<"inbox" | "automations" | "blasts" | "texts">("inbox");
  if (!data?.connected) return null;
  return (
    <Card>
      <CardHeader
        title={
          <span className="flex items-center gap-2">
            <Workflow className="h-4 w-4 text-brand-600" /> Texting automations
          </span>
        }
        description="Replies, texts your agents send during calls, after calls and when nobody picks up, and one-off blasts."
      />
      <div className="space-y-4 p-5">
        <Tabs
          value={tab}
          onChange={setTab}
          tabs={[
            { value: "inbox", label: `Inbox${data.unread ? ` (${data.unread})` : ""}` },
            { value: "automations", label: `Automations${data.automations.length ? ` (${data.automations.length})` : ""}` },
            { value: "blasts", label: "Blasts" },
            { value: "texts", label: "Texts" },
          ]}
        />
        {tab === "inbox" && <Inbox onRead={() => void mutate()} />}
        {tab === "automations" && <AutomationList data={data} onChanged={() => void mutate()} />}
        {tab === "blasts" && <Blasts data={data} onChanged={() => void mutate()} />}
        {tab === "texts" && <TextLog />}
        <Replies data={data} />
      </div>
    </Card>
  );
}

function AutomationList({ data, onChanged }: { data: Overview; onChanged: () => void }) {
  const toast = useToast();
  const [editing, setEditing] = useState<Automation | "new" | null>(null);

  async function toggle(a: Automation) {
    try {
      await patch(`/api/texting/automations/${a.id}`, { enabled: !a.enabled });
      onChanged();
    } catch (e) {
      toast((e as Error).message, "error");
    }
  }

  return (
    <div className="space-y-3">
      {data.automations.length === 0 ? (
        <p className="text-sm text-zinc-500">
          No automations yet. Start with a “sorry I missed you” text when nobody picks up, or a confirmation after a booking.
        </p>
      ) : (
        <ul className="divide-y divide-zinc-100 rounded-lg border border-zinc-200">
          {data.automations.map((a) => (
            <li key={a.id} className="flex items-start justify-between gap-3 px-4 py-3">
              <button type="button" className="min-w-0 flex-1 text-left" onClick={() => setEditing(a)}>
                <div className="flex flex-wrap items-center gap-2 text-sm font-medium text-zinc-900">
                  {a.name}
                  <Badge tone="brand">{triggerLabel(a.trigger)}</Badge>
                  {a.steps.length > 1 && <Badge>{a.steps.length} texts</Badge>}
                </div>
                <div className="mt-0.5 truncate text-xs text-zinc-500">
                  {a.agent_name || "All agents"} · {a.steps[0]?.body}
                </div>
              </button>
              <label className="flex shrink-0 cursor-pointer items-center gap-2 text-xs text-zinc-500">
                <input type="checkbox" className="h-4 w-4 accent-brand-600" checked={a.enabled} onChange={() => void toggle(a)} />
                {a.enabled ? "On" : "Off"}
              </label>
            </li>
          ))}
        </ul>
      )}
      <Button size="sm" onClick={() => setEditing("new")}>
        <Plus className="h-3.5 w-3.5" /> New automation
      </Button>
      {editing && (
        <AutomationEditor
          initial={editing === "new" ? null : editing}
          data={data}
          onClose={() => setEditing(null)}
          onSaved={() => {
            setEditing(null);
            onChanged();
          }}
        />
      )}
    </div>
  );
}

function AutomationEditor({ initial, data, onClose, onSaved }: { initial: Automation | null; data: Overview; onClose: () => void; onSaved: () => void }) {
  const toast = useToast();
  const [trigger, setTrigger] = useState<Trigger>(initial?.trigger ?? "no_answer");
  const [name, setName] = useState(initial?.name ?? "");
  const [agentId, setAgentId] = useState(initial?.agent_id ?? "");
  const [outcomes, setOutcomes] = useState<string[]>(initial?.outcomes ?? []);
  const [when, setWhen] = useState(initial?.when ?? "");
  const [steps, setSteps] = useState<Step[]>(initial?.steps?.length ? initial.steps : [{ delay_minutes: 0, body: "" }]);
  const [stopOnReply, setStopOnReply] = useState(initial?.stop_on_reply ?? true);
  const [once, setOnce] = useState(initial?.once_per_contact ?? true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  function setStep(i: number, s: Partial<Step>) {
    setSteps((all) => all.map((x, j) => (j === i ? { ...x, ...s } : x)));
  }

  async function save() {
    setBusy(true);
    setError("");
    const body = {
      name,
      trigger,
      outcomes: trigger === "after_call" ? outcomes : [],
      when: trigger === "during_call" ? when : "",
      steps,
      stop_on_reply: stopOnReply,
      once_per_contact: once,
      ...(initial ? (agentId ? { agent_id: agentId } : { clear_agent: true }) : { agent_id: agentId || null }),
    };
    try {
      if (initial) await patch(`/api/texting/automations/${initial.id}`, body);
      else await post("/api/texting/automations", body);
      toast(initial ? "Automation saved" : "Automation created");
      onSaved();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }

  async function remove() {
    if (!initial || !confirm(`Delete “${initial.name}”? Texts it has waiting to go out are cancelled.`)) return;
    try {
      await del(`/api/texting/automations/${initial.id}`);
      onSaved();
    } catch (e) {
      setError((e as Error).message);
    }
  }

  return (
    <Modal open onClose={onClose} title={initial ? "Edit automation" : "New texting automation"} wide>
      <div className="space-y-4">
        {!initial && (
          <div className="grid gap-2 sm:grid-cols-3">
            {TRIGGERS.map((t) => (
              <button
                key={t.value}
                type="button"
                onClick={() => setTrigger(t.value)}
                className={cn(
                  "rounded-lg border p-3 text-left text-sm transition",
                  trigger === t.value ? "border-brand-500 bg-brand-50/60 ring-1 ring-brand-500" : "border-zinc-200 hover:border-zinc-300",
                )}
              >
                <div className="font-medium text-zinc-900">{t.label}</div>
                <div className="mt-0.5 text-xs text-zinc-500">{t.hint}</div>
              </button>
            ))}
          </div>
        )}
        <div className="grid gap-4 sm:grid-cols-2">
          <Field label="Name">
            <Input value={name} onChange={(e) => setName(e.target.value)} placeholder={trigger === "during_call" ? "Listing link" : "Sorry I missed you"} />
          </Field>
          <Field label="Agent">
            <Select value={agentId} onChange={(e) => setAgentId(e.target.value)}>
              <option value="">All agents</option>
              {data.agents.map((a) => (
                <option key={a.id} value={a.id}>
                  {a.name}
                </option>
              ))}
            </Select>
          </Field>
        </div>
        {trigger === "during_call" && (
          <Field label="When should the agent send it?" hint="The agent reads this to decide. It tells the caller it's texting them.">
            <Input value={when} onChange={(e) => setWhen(e.target.value)} placeholder="When they ask for the listing link, or right after booking" />
          </Field>
        )}
        {trigger === "after_call" && (
          <Field label="Only after these results" hint="Pick none to text after any real conversation.">
            <div className="flex flex-wrap gap-1.5">
              {OUTCOMES.map((o) => {
                const on = outcomes.includes(o.value);
                return (
                  <button
                    key={o.value}
                    type="button"
                    onClick={() => setOutcomes((all) => (on ? all.filter((x) => x !== o.value) : [...all, o.value]))}
                    className={cn("rounded-full border px-2.5 py-1 text-xs", on ? "border-brand-500 bg-brand-50 text-brand-700" : "border-zinc-200 text-zinc-600 hover:border-zinc-300")}
                  >
                    {o.label}
                  </button>
                );
              })}
            </div>
          </Field>
        )}
        <div className="space-y-3">
          {steps.map((s, i) => (
            <div key={i} className="rounded-lg border border-zinc-200 p-3">
              <div className="mb-2 flex items-center justify-between gap-2 text-xs text-zinc-500">
                <span className="font-medium text-zinc-700">Text {i + 1}</span>
                <span className="flex items-center gap-2">
                  {(i > 0 || trigger !== "during_call") && (
                    <Select
                      className="h-7 w-auto text-xs"
                      value={String(s.delay_minutes)}
                      onChange={(e) => setStep(i, { delay_minutes: Number(e.target.value) })}
                      aria-label="When to send"
                    >
                      {[0, 2, 5, 15, 30, 60, 120, 240, 1440, 2880, 4320, 10080].map((m) => (
                        <option key={m} value={m}>
                          {i === 0 ? (m ? `${waitLabel(m).replace(" later", "")} after the call` : "Right after the call") : waitLabel(m).replace("right away", "With the previous one")}
                        </option>
                      ))}
                    </Select>
                  )}
                  {steps.length > 1 && (
                    <button type="button" onClick={() => setSteps((all) => all.filter((_, j) => j !== i))} className="text-zinc-400 hover:text-red-600" aria-label="Remove text">
                      <Trash2 className="h-3.5 w-3.5" />
                    </button>
                  )}
                </span>
              </div>
              <Textarea
                rows={3}
                value={s.body}
                maxLength={640}
                onChange={(e) => setStep(i, { body: e.target.value })}
                placeholder={i === 0 ? "Hi {{first_name}}, it's {{agent_name}} with {{business_name}} — sorry I missed you. Is now a better time?" : "Following up, {{first_name}} — still interested?"}
              />
            </div>
          ))}
          {steps.length < 10 && (
            <Button size="sm" variant="ghost" onClick={() => setSteps((all) => [...all, { delay_minutes: 1440, body: "" }])}>
              <Plus className="h-3.5 w-3.5" /> Add a follow-up text
            </Button>
          )}
          <p className="text-xs text-zinc-500">
            Fill-ins: {data.variables.map((v) => `{{${v}}}`).join(" ")}. Any contact field works too. Texts never go out before 8 AM or after 9 PM where
            the contact lives, or to anyone who replied STOP or is on your do-not-call list.
          </p>
        </div>
        {trigger !== "during_call" && (
          <div className="space-y-2 text-sm text-zinc-700">
            <label className="flex items-start gap-2">
              <input type="checkbox" className="mt-0.5 h-4 w-4 accent-brand-600" checked={stopOnReply} onChange={(e) => setStopOnReply(e.target.checked)} />
              Stop the remaining texts when they reply
            </label>
            <label className="flex items-start gap-2">
              <input type="checkbox" className="mt-0.5 h-4 w-4 accent-brand-600" checked={once} onChange={(e) => setOnce(e.target.checked)} />
              Only once per contact
            </label>
          </div>
        )}
        {error && <Notice tone="red">{error}</Notice>}
        <div className="flex justify-between gap-2">
          <div>
            {initial && (
              <Button variant="ghost" onClick={() => void remove()}>
                Delete
              </Button>
            )}
          </div>
          <div className="flex gap-2">
            <Button variant="ghost" onClick={onClose}>
              Cancel
            </Button>
            <Button variant="primary" loading={busy} onClick={() => void save()} disabled={!steps.some((s) => s.body.trim()) || (trigger === "during_call" && !when.trim())}>
              Save
            </Button>
          </div>
        </div>
      </div>
    </Modal>
  );
}

function Blasts({ data, onChanged }: { data: Overview; onChanged: () => void }) {
  const toast = useToast();
  const { data: camps } = useSWR<{ campaigns: { id: string; name: string }[] }>("/api/campaigns/", fetcher);
  const [body, setBody] = useState("");
  const [campaignId, setCampaignId] = useState("");
  const [tag, setTag] = useState("");
  const [preview, setPreview] = useState<{ recipients: number; preview: string } | null>(null);
  const [busy, setBusy] = useState(false);

  const payload = { body, campaign_id: campaignId || null, tag: tag || null };

  async function check() {
    setBusy(true);
    try {
      setPreview(await post("/api/texting/blasts", payload));
    } catch (e) {
      toast((e as Error).message, "error");
    } finally {
      setBusy(false);
    }
  }

  async function send() {
    if (!preview || !confirm(`Text ${preview.recipients} contact${preview.recipients === 1 ? "" : "s"} now?`)) return;
    setBusy(true);
    try {
      const out = await post<{ recipients: number }>("/api/texting/blasts", { ...payload, confirm: true });
      toast(`Sending to ${out.recipients} contacts`);
      setBody("");
      setPreview(null);
      onChanged();
    } catch (e) {
      toast((e as Error).message, "error");
    } finally {
      setBusy(false);
    }
  }

  async function stop(b: Blast) {
    try {
      await post(`/api/texting/blasts/${b.id}/cancel`);
      onChanged();
    } catch (e) {
      toast((e as Error).message, "error");
    }
  }

  return (
    <div className="space-y-4">
      <div className="space-y-3 rounded-lg border border-zinc-200 p-4">
        <div className="grid gap-3 sm:grid-cols-2">
          <Field label="Who">
            <Select value={campaignId} onChange={(e) => { setCampaignId(e.target.value); setPreview(null); }}>
              <option value="">All contacts</option>
              {camps?.campaigns.map((c) => (
                <option key={c.id} value={c.id}>
                  Contacts in {c.name}
                </option>
              ))}
            </Select>
          </Field>
          <Field label="Only with tag" hint="Optional.">
            <Input value={tag} onChange={(e) => { setTag(e.target.value); setPreview(null); }} placeholder="e.g. open-house" />
          </Field>
        </div>
        <Field label="Message">
          <Textarea rows={3} maxLength={600} value={body} onChange={(e) => { setBody(e.target.value); setPreview(null); }} placeholder="Hi {{first_name}}, we're hosting an open house on Sunday…" />
        </Field>
        {preview && (
          <Notice tone="blue">
            {preview.recipients} contact{preview.recipients === 1 ? "" : "s"} will get: “{preview.preview}”. Only text people who agreed to hear from you.
          </Notice>
        )}
        <div className="flex gap-2">
          <Button size="sm" onClick={() => void check()} loading={busy && !preview} disabled={!body.trim()}>
            Preview
          </Button>
          <Button size="sm" variant="primary" onClick={() => void send()} loading={busy && !!preview} disabled={!preview || !preview.recipients}>
            <Megaphone className="h-3.5 w-3.5" /> Send
          </Button>
        </div>
      </div>
      {data.blasts.length > 0 && (
        <ul className="divide-y divide-zinc-100 rounded-lg border border-zinc-200 text-sm">
          {data.blasts.map((b) => (
            <li key={b.id} className="flex items-center justify-between gap-3 px-4 py-2.5">
              <div className="min-w-0">
                <div className="truncate text-zinc-800">{b.body}</div>
                <div className="text-xs text-zinc-500">
                  {new Date(b.created_at).toLocaleString()} · {b.counts.sent ?? 0}/{b.total} sent
                  {b.counts.failed ? ` · ${b.counts.failed} failed` : ""}
                </div>
              </div>
              {b.status === "sending" ? (
                <Button size="sm" variant="ghost" onClick={() => void stop(b)}>
                  Stop
                </Button>
              ) : (
                <Badge tone={b.status === "done" ? "green" : "gray"}>{b.status === "done" ? "Done" : "Stopped"}</Badge>
              )}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

function TextLog() {
  const toast = useToast();
  const { data, mutate } = useSWR<{ messages: Text[] }>("/api/texting/messages?limit=100", fetcher, { refreshInterval: 15000 });
  if (!data) return null;
  if (!data.messages.length) return <p className="text-sm text-zinc-500">No texts yet.</p>;

  async function cancel(id: string) {
    try {
      await post(`/api/texting/messages/${id}/cancel`);
      await mutate();
    } catch (e) {
      toast((e as Error).message, "error");
    }
  }

  return (
    <ul className="max-h-[28rem] divide-y divide-zinc-100 overflow-y-auto rounded-lg border border-zinc-200 text-sm">
      {data.messages.map((m) => (
        <li key={m.id} className="space-y-1 px-4 py-2.5">
          <div className="flex flex-wrap items-center gap-2 text-xs text-zinc-500">
            <span className="font-medium text-zinc-800">{m.direction === "in" ? "From" : "To"} {m.contact_name || m.phone}</span>
            <Badge tone={STATUS_TONE[m.status] ?? "gray"}>{m.status === "queued" ? "Scheduled" : m.status === "received" ? "Reply" : m.status}</Badge>
            {m.source && <span>{m.source}</span>}
            <span>{new Date(m.sent_at ?? m.send_at ?? m.created_at).toLocaleString()}</span>
            {m.status === "queued" && (
              <button type="button" className="text-zinc-400 hover:text-red-600" onClick={() => void cancel(m.id)}>
                Cancel
              </button>
            )}
          </div>
          <div className={cn("whitespace-pre-line", m.direction === "in" ? "text-brand-800" : "text-zinc-700")}>{m.body}</div>
          {m.error && m.status !== "sent" && <div className="text-xs text-zinc-500">{m.error}</div>}
        </li>
      ))}
    </ul>
  );
}

/** Where replies come back, so STOPs and answers are handled. */
function Replies({ data }: { data: Overview }) {
  const toast = useToast();
  const [busy, setBusy] = useState(false);
  if (!data.reply_url) return null;

  async function connect() {
    setBusy(true);
    try {
      await post("/api/texting/replies/connect");
      toast("Replies now come back to BlackSync");
    } catch (e) {
      toast((e as Error).message, "error");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="rounded-lg bg-zinc-50 p-3 text-xs text-zinc-600">
      <div className="mb-1 font-medium text-zinc-800">Replies and STOPs</div>
      So replies stop sequences and STOP opts people out, your number's incoming texts need to come to BlackSync.{" "}
      <button type="button" className="font-medium text-brand-700 hover:underline disabled:opacity-50" disabled={busy} onClick={() => void connect()}>
        {busy ? "Setting it up…" : "Set it up for me"}
      </button>{" "}
      (replaces your number's current incoming-text setting), or paste this into it:
      <code className="mt-1 block break-all rounded bg-white px-2 py-1 text-zinc-700 ring-1 ring-zinc-200">{data.reply_url}</code>
    </div>
  );
}

interface Conversation {
  phone: string;
  lead_id: string | null;
  name: string;
  opted_out: boolean;
  last_body: string;
  last_direction: "in" | "out";
  last_at: string;
  unread: number;
  replied: boolean;
}

interface Thread {
  phone: string;
  name: string;
  lead_id: string | null;
  blocked: string | null;
  messages: { id: string; direction: "in" | "out"; body: string; status: string; error: string | null; at: string; source: string }[];
}

function when(iso: string) {
  const d = new Date(iso);
  return d.toDateString() === new Date().toDateString()
    ? d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" })
    : d.toLocaleDateString([], { month: "short", day: "numeric" });
}

/** Two-way texting: every conversation, newest first; open one to read and reply. */
function Inbox({ onRead }: { onRead: () => void }) {
  const [onlyReplies, setOnlyReplies] = useState(false);
  const [open, setOpen] = useState<string | null>(null);
  const { data, mutate } = useSWR<{ conversations: Conversation[] }>("/api/texting/conversations", fetcher, { refreshInterval: 10000 });
  if (!data) return null;
  const list = data.conversations.filter((c) => !onlyReplies || c.replied);
  if (open) {
    return (
      <ThreadView
        phone={open}
        onBack={() => {
          setOpen(null);
          void mutate();
        }}
        onRead={() => {
          onRead();
          void mutate();
        }}
      />
    );
  }
  return (
    <div className="space-y-2">
      <label className="flex items-center gap-2 text-xs text-zinc-600">
        <input type="checkbox" className="h-3.5 w-3.5 accent-brand-600" checked={onlyReplies} onChange={(e) => setOnlyReplies(e.target.checked)} />
        Only people who replied
      </label>
      {list.length === 0 ? (
        <p className="text-sm text-zinc-500">{onlyReplies ? "No replies yet." : "No texts yet. Conversations show up here once texts go out or someone texts your number."}</p>
      ) : (
        <ul className="max-h-[28rem] divide-y divide-zinc-100 overflow-y-auto rounded-lg border border-zinc-200">
          {list.map((c) => (
            <li key={c.phone}>
              <button type="button" onClick={() => setOpen(c.phone)} className="flex w-full items-start gap-3 px-4 py-2.5 text-left hover:bg-zinc-50">
                <div className="min-w-0 flex-1">
                  <div className="flex items-center gap-2 text-sm">
                    <span className={cn("truncate text-zinc-900", c.unread > 0 && "font-semibold")}>{c.name || c.phone}</span>
                    {c.opted_out && <Badge tone="gray">Opted out</Badge>}
                  </div>
                  <div className={cn("truncate text-xs", c.unread ? "text-zinc-800" : "text-zinc-500")}>
                    {c.last_direction === "out" ? "You: " : ""}
                    {c.last_body}
                  </div>
                </div>
                <div className="flex shrink-0 flex-col items-end gap-1">
                  <span className="text-[11px] text-zinc-400">{when(c.last_at)}</span>
                  {c.unread > 0 && <span className="rounded-full bg-brand-600 px-1.5 text-[10px] font-semibold text-white">{c.unread}</span>}
                </div>
              </button>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

function ThreadView({ phone, onBack, onRead }: { phone: string; onBack: () => void; onRead: () => void }) {
  const toast = useToast();
  const key = `/api/texting/conversations/${encodeURIComponent(phone)}`;
  const { data, mutate } = useSWR<Thread>(key, fetcher, { refreshInterval: 8000 });
  const [body, setBody] = useState("");
  const [busy, setBusy] = useState(false);
  const end = useRef<HTMLDivElement>(null);
  const count = data?.messages.length ?? 0;

  useEffect(() => {
    if (count) onRead();
    end.current?.scrollIntoView({ block: "nearest" });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [count]);

  async function send() {
    if (!body.trim()) return;
    setBusy(true);
    try {
      await post(`${key}/reply`, { body: body.trim() });
      setBody("");
      await mutate();
    } catch (e) {
      toast((e as Error).message, "error");
      await mutate();
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="space-y-3">
      <div className="flex items-center gap-2">
        <button type="button" onClick={onBack} className="rounded p-1 text-zinc-500 hover:bg-zinc-100" aria-label="Back to conversations">
          <ArrowLeft className="h-4 w-4" />
        </button>
        <div className="min-w-0">
          <div className="truncate text-sm font-medium text-zinc-900">{data?.name || phone}</div>
          {data?.name && <div className="text-xs text-zinc-500">{phone}</div>}
        </div>
      </div>
      <div className="max-h-[24rem] space-y-2 overflow-y-auto rounded-lg border border-zinc-200 bg-zinc-50/60 p-3">
        {data?.messages.map((m) => (
          <div key={m.id} className={cn("flex", m.direction === "out" ? "justify-end" : "justify-start")}>
            <div className="max-w-[80%]">
              <div
                className={cn(
                  "whitespace-pre-line rounded-2xl px-3 py-2 text-sm",
                  m.direction === "out" ? "bg-brand-600 text-white" : "bg-white text-zinc-800 ring-1 ring-zinc-200",
                  m.status === "failed" && "bg-red-50 text-red-800 ring-1 ring-red-200",
                  m.status === "queued" && "opacity-60",
                )}
              >
                {m.body}
              </div>
              <div className={cn("mt-0.5 text-[11px] text-zinc-400", m.direction === "out" && "text-right")}>
                {m.status === "queued" ? "Scheduled " : ""}
                {when(m.at)}
                {m.source ? ` · ${m.source}` : ""}
                {m.status === "failed" ? ` · Not sent: ${m.error ?? ""}` : ""}
              </div>
            </div>
          </div>
        ))}
        <div ref={end} />
      </div>
      {data?.blocked ? (
        <Notice tone="amber">You can't text them: {data.blocked}</Notice>
      ) : (
        <div className="flex items-end gap-2">
          <Textarea
            rows={2}
            maxLength={600}
            value={body}
            onChange={(e) => setBody(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && !e.shiftKey) {
                e.preventDefault();
                void send();
              }
            }}
            placeholder="Type a reply…"
          />
          <Button variant="primary" loading={busy} disabled={!body.trim()} onClick={() => void send()} aria-label="Send">
            <Send className="h-4 w-4" />
          </Button>
        </div>
      )}
    </div>
  );
}
