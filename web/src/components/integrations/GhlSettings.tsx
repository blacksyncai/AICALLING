"use client";

import { CalendarDays, CheckCircle2, GitBranch, PhoneCall, RefreshCw, Tags, Trash2, Webhook } from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import useSWR from "swr";
import { PipelineSync, type Connection, type Provider } from "@/components/integrations/CrmIntegrations";
import { Badge, Button, Card, Field, Notice, Select, Spinner, Toggle } from "@/components/ui";
import { del, fetcher, patch, post, put } from "@/lib/api";
import { cn } from "@/lib/utils";

type GhlSettings = {
  assigned_user_id?: string; timezone?: string; triggers?: Record<string, string>; tags?: Record<string, string[]>;
  create_tasks?: boolean; task_assignee?: string; field_map?: Record<string, string>; transcript_note?: boolean;
};
type StageRule = {
  id: string; pipeline_id: string; pipeline_name: string; stage_id: string; stage_name: string; agent_id: string;
  agent_name?: string; event: string; enabled: boolean; called: number; last_error: string | null;
};
type Overview = {
  settings: GhlSettings; events: string[]; location_id: string | null; trigger_url: string; problem: string | null;
  calendars: { id: string; name: string; duration: number; active: boolean }[]; users: { id: string; name: string }[];
  custom_fields: { id: string; name: string; key: string; type: string }[]; tags: string[];
  pipelines: { id: string; name: string; stages: { id: string; label: string }[] }[];
  stage_rules: StageRule[]; result_fields: string[];
  agents: { id: string; name: string; status: string; ghl_calendar_id: string | null; calendar: string | null }[];
};

const EVENT_LABELS: Record<string, string> = {
  new_lead: "New lead", callback_request: "Callback requested", appointment_confirmation: "Appointment confirmation",
  appointment_reminder: "Appointment reminder", no_show: "No-show recovery", reactivation: "Reactivation (needs consent)",
  tag_added: "Tag added", stage_changed: "Stage changed",
};
const OUTCOME_TAGS: { key: string; label: string }[] = [
  { key: "meeting_booked", label: "Booked" }, { key: "interested", label: "Interested" }, { key: "callback", label: "Callback" },
  { key: "not_interested", label: "Not interested" }, { key: "no_answer", label: "No answer" }, { key: "voicemail", label: "Voicemail" },
];
const RESULT_LABELS: Record<string, string> = {
  summary: "Call summary", outcome: "Call outcome", duration_seconds: "Call length (seconds)", next_action: "Next step",
  appointment_time: "Appointment time", transfer_status: "Transfer status",
};
const ZONES = ["America/New_York", "America/Detroit", "America/Chicago", "America/Denver", "America/Phoenix", "America/Los_Angeles", "America/Anchorage", "Pacific/Honolulu"];
const errText = (e: unknown) => (e as Error).message;

function Step({ n, icon: Icon, title, done, children, hint }: {
  n: number; icon: typeof CalendarDays; title: string; done?: boolean; hint?: string; children: React.ReactNode;
}) {
  return (
    <Card className="space-y-4 p-5">
      <div className="flex items-start gap-3">
        <span className={cn("flex h-7 w-7 shrink-0 items-center justify-center rounded-full text-xs font-semibold",
          done ? "bg-emerald-100 text-emerald-700" : "bg-zinc-100 text-zinc-600")}>
          {done ? <CheckCircle2 className="h-4 w-4" /> : n}
        </span>
        <div className="min-w-0">
          <div className="flex items-center gap-2 text-[15px] font-semibold text-zinc-900"><Icon className="h-4 w-4 text-zinc-500" /> {title}</div>
          {hint && <p className="mt-0.5 text-xs text-zinc-500">{hint}</p>}
        </div>
      </div>
      {children}
    </Card>
  );
}

function Saved({ m }: { m?: { ok: boolean; text: string } }) {
  return m ? <span className={cn("text-sm", m.ok ? "text-emerald-700" : "text-red-600")}>{m.text}</span> : null;
}

/** GoHighLevel, set up natively: everything is picked from the connected sub-account (no IDs to copy). */
export function GhlSettingsPanel({ p, c, onSaved }: { p: Provider; c: Connection; onSaved: () => void }) {
  const { data, mutate, isLoading, error } = useSWR<Overview>("/api/integrations/crm/highlevel/ghl", fetcher, { revalidateOnFocus: false });
  const [s, setS] = useState<GhlSettings>({});
  const [msg, setMsg] = useState<Record<string, { ok: boolean; text: string }>>({});

  useEffect(() => { if (data) setS(data.settings); }, [data]);

  if (error) return <Notice tone="red">Couldn&apos;t read GoHighLevel: {errText(error)}</Notice>;
  if (isLoading || !data) {
    return <div className="flex items-center gap-2 rounded-xl border border-zinc-200 bg-white p-4 text-sm text-zinc-500"><Spinner /> Reading your GoHighLevel sub-account…</div>;
  }

  const say = (step: string, ok: boolean, text: string) => setMsg((m) => ({ ...m, [step]: { ok, text } }));
  const saveSettings = async (step: string, body: Partial<GhlSettings>) => {
    try {
      await put("/api/integrations/crm/highlevel/ghl", body);
      await mutate();
      say(step, true, "Saved.");
    } catch (e) {
      say(step, false, errText(e));
    }
  };

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <p className="text-sm text-zinc-600">Everything below is read live from your GoHighLevel sub-account. Pick, don&apos;t paste.</p>
        <Button size="sm" variant="ghost" onClick={() => void mutate()}><RefreshCw className="h-4 w-4" /> Refresh from GHL</Button>
      </div>
      {data.problem && <Notice tone="amber">{data.problem}</Notice>}

      <CalendarStep data={data} s={s} setS={setS} msg={msg.cal} onDone={async (ok, text) => { say("cal", ok, text); await mutate(); }} />

      <Step n={2} icon={GitBranch} title="Pipeline and stages" done={!!c.pipeline}
        hint="After every call, move the contact's opportunity to the stage that matches the result.">
        <PipelineSync p={p} c={c} onSaved={onSaved} />
      </Step>

      <StageRules data={data} onChange={async () => { await mutate(); }} />

      <AfterCall data={data} s={s} setS={setS} msg={msg.after} save={(b) => saveSettings("after", b)} />

      <WorkflowTriggers data={data} s={s} setS={setS} msg={msg.wf} save={(b) => saveSettings("wf", b)} />

      <TestStep data={data} />
    </div>
  );
}

function CalendarStep({ data, s, setS, onDone, msg }: {
  data: Overview; s: GhlSettings; setS: (s: GhlSettings) => void; onDone: (ok: boolean, text: string) => Promise<void>; msg?: { ok: boolean; text: string };
}) {
  const current = data.agents.find((a) => a.ghl_calendar_id)?.ghl_calendar_id ?? "";
  const [cal, setCal] = useState(current);
  const [chosen, setChosen] = useState<Set<string>>(new Set());
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    setCal(current);
    setChosen(new Set(data.agents.filter((a) => a.ghl_calendar_id && a.ghl_calendar_id === current).map((a) => a.id)));
  }, [data, current]);

  async function apply() {
    setBusy(true);
    try {
      await put("/api/integrations/crm/highlevel/ghl", { assigned_user_id: s.assigned_user_id ?? "", ...(s.timezone ? { timezone: s.timezone } : {}) });
      await post("/api/integrations/crm/highlevel/ghl/calendar", { calendar_id: cal, agent_ids: [...chosen], timezone: s.timezone || undefined });
      await onDone(true, chosen.size ? `${chosen.size} agent${chosen.size > 1 ? "s" : ""} now book into this calendar.` : "Saved. No agents book into this calendar.");
    } catch (e) {
      await onDone(false, errText(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <Step n={1} icon={CalendarDays} title="Booking calendar" done={!!current}
      hint="During calls, agents check open times, book, confirm, reschedule and cancel in this calendar. Its durations, buffers and hours apply.">
      <div className="grid gap-4 sm:grid-cols-3">
        <Field label="Calendar">
          <Select value={cal} onChange={(e) => setCal(e.target.value)}>
            <option value="">Choose a calendar</option>
            {data.calendars.map((x) => <option key={x.id} value={x.id} disabled={!x.active}>{x.name} ({x.duration} min){x.active ? "" : " · off"}</option>)}
          </Select>
        </Field>
        <Field label="Assign appointments to">
          <Select value={s.assigned_user_id ?? ""} onChange={(e) => setS({ ...s, assigned_user_id: e.target.value })}>
            <option value="">Calendar&apos;s own rules</option>
            {data.users.map((u) => <option key={u.id} value={u.id}>{u.name}</option>)}
          </Select>
        </Field>
        <Field label="Time zone agents say times in">
          <Select value={s.timezone ?? ""} onChange={(e) => setS({ ...s, timezone: e.target.value })}>
            <option value="">Account time zone</option>
            {ZONES.map((z) => <option key={z} value={z}>{z.split("/")[1].replace("_", " ")}</option>)}
          </Select>
        </Field>
      </div>
      <div>
        <div className="mb-1.5 text-xs font-medium text-zinc-700">Agents that book into it</div>
        <div className="flex flex-wrap gap-2">
          {data.agents.map((a) => {
            const on = chosen.has(a.id);
            return (
              <button key={a.id} type="button"
                onClick={() => setChosen((prev) => { const n = new Set(prev); if (on) n.delete(a.id); else n.add(a.id); return n; })}
                className={cn("rounded-full border px-3 py-1 text-sm transition", on ? "border-brand-600 bg-brand-50 text-brand-700" : "border-zinc-200 text-zinc-600 hover:border-zinc-300")}>
                {on ? "✓ " : ""}{a.name}{a.status === "paused" ? " · paused" : ""}
              </button>
            );
          })}
        </div>
      </div>
      <div className="flex flex-wrap items-center gap-3">
        <Button onClick={() => void apply()} loading={busy} disabled={!cal}>Save calendar</Button>
        <Saved m={msg} />
      </div>
    </Step>
  );
}

function StageRules({ data, onChange }: { data: Overview; onChange: () => Promise<void> }) {
  const [f, setF] = useState({ pipeline_id: "", stage_id: "", agent_id: "", event: "stage_changed" });
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState("");
  const pipe = data.pipelines.find((x) => x.id === f.pipeline_id);

  async function run(fn: () => Promise<unknown>) {
    setBusy(true);
    setErr("");
    try {
      await fn();
      await onChange();
    } catch (e) {
      setErr(errText(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <Step n={3} icon={PhoneCall} title="Call when a deal enters a stage" done={data.stage_rules.some((r) => r.enabled)}
      hint="No GHL workflow needed. Only deals that move into the stage after you turn this on get called, once per move, inside local calling hours. DND and do-not-call contacts are skipped.">
      {data.stage_rules.length > 0 && (
        <ul className="divide-y divide-zinc-100 rounded-lg ring-1 ring-zinc-100">
          {data.stage_rules.map((r) => (
            <li key={r.id} className="flex flex-wrap items-center gap-3 px-3 py-2 text-sm">
              <span className="min-w-0 flex-1 text-zinc-700">
                <b>{r.pipeline_name}</b> → <b>{r.stage_name}</b>: call with {r.agent_name ?? data.agents.find((a) => a.id === r.agent_id)?.name ?? "agent"}
                <span className="text-zinc-400"> · {EVENT_LABELS[r.event] ?? r.event} · {r.called} called</span>
                {r.last_error && <span className="block text-xs text-red-600">{r.last_error}</span>}
              </span>
              <div className="w-24">
                <Toggle label={r.enabled ? "On" : "Off"} checked={r.enabled}
                  onChange={(v) => void run(() => patch(`/api/integrations/crm/highlevel/ghl/stage-rules/${r.id}`, { enabled: v }))} />
              </div>
              <button type="button" aria-label="Delete rule" className="rounded p-1 text-zinc-400 hover:bg-zinc-100 hover:text-red-600"
                onClick={() => void run(() => del(`/api/integrations/crm/highlevel/ghl/stage-rules/${r.id}`))}>
                <Trash2 className="h-4 w-4" />
              </button>
            </li>
          ))}
        </ul>
      )}
      <div className="grid gap-3 sm:grid-cols-4">
        <Select value={f.pipeline_id} onChange={(e) => setF({ ...f, pipeline_id: e.target.value, stage_id: "" })} aria-label="Pipeline">
          <option value="">Pipeline</option>
          {data.pipelines.map((x) => <option key={x.id} value={x.id}>{x.name}</option>)}
        </Select>
        <Select value={f.stage_id} disabled={!pipe} onChange={(e) => setF({ ...f, stage_id: e.target.value })} aria-label="Stage">
          <option value="">Stage</option>
          {pipe?.stages.map((st) => <option key={st.id} value={st.id}>{st.label}</option>)}
        </Select>
        <Select value={f.agent_id} onChange={(e) => setF({ ...f, agent_id: e.target.value })} aria-label="Agent">
          <option value="">Agent</option>
          {data.agents.map((a) => <option key={a.id} value={a.id}>{a.name}</option>)}
        </Select>
        <Select value={f.event} onChange={(e) => setF({ ...f, event: e.target.value })} aria-label="Call type">
          {data.events.filter((e) => e !== "reactivation").map((e) => <option key={e} value={e}>{EVENT_LABELS[e] ?? e}</option>)}
        </Select>
      </div>
      <div className="flex flex-wrap items-center gap-3">
        <Button loading={busy} disabled={!f.pipeline_id || !f.stage_id || !f.agent_id}
          onClick={() => void run(async () => { await post("/api/integrations/crm/highlevel/ghl/stage-rules", f); setF({ ...f, stage_id: "" }); })}>
          Add stage rule
        </Button>
        {err && <span className="text-sm text-red-600">{err}</span>}
      </div>
    </Step>
  );
}

function AfterCall({ data, s, setS, save, msg }: {
  data: Overview; s: GhlSettings; setS: (s: GhlSettings) => void; save: (b: Partial<GhlSettings>) => Promise<void>; msg?: { ok: boolean; text: string };
}) {
  const fieldMap = s.field_map ?? {};
  const tags = s.tags ?? {};
  const fieldsById = useMemo(() => Object.fromEntries(data.custom_fields.map((f) => [f.id, f])), [data.custom_fields]);
  const resultFields = data.result_fields.length ? data.result_fields : Object.keys(RESULT_LABELS);
  return (
    <Step n={4} icon={Tags} title="What every call writes back" hint="A note with the summary, outcome and recording link is always added. Choose the rest.">
      <div className="grid gap-4 sm:grid-cols-2">
        <Toggle label="Add the full transcript as a note" checked={s.transcript_note !== false} onChange={(v) => setS({ ...s, transcript_note: v })} />
        <Toggle label="Create a task when someone asks for a callback" checked={s.create_tasks !== false} onChange={(v) => setS({ ...s, create_tasks: v })} />
      </div>
      {s.create_tasks !== false && (
        <Field label="Callback tasks go to">
          <Select value={s.task_assignee ?? ""} onChange={(e) => setS({ ...s, task_assignee: e.target.value })}>
            <option value="">Unassigned</option>
            {data.users.map((u) => <option key={u.id} value={u.id}>{u.name}</option>)}
          </Select>
        </Field>
      )}
      <div>
        <div className="mb-1.5 text-xs font-medium text-zinc-700">Tags to add, by call result</div>
        <datalist id="ghl-tags">{data.tags.map((t) => <option key={t} value={t} />)}</datalist>
        <div className="grid gap-2 sm:grid-cols-2">
          {OUTCOME_TAGS.map((o) => (
            <label key={o.key} className="flex items-center gap-2 text-sm">
              <span className="w-28 shrink-0 text-zinc-600">{o.label}</span>
              <input list="ghl-tags" className="h-9 w-full rounded-lg border border-zinc-200 px-2 text-sm" placeholder="Pick or type tags, comma-separated"
                value={(tags[o.key] ?? []).join(", ")}
                onChange={(e) => setS({ ...s, tags: { ...tags, [o.key]: e.target.value.split(",").map((x) => x.trim()).filter(Boolean) } })} />
            </label>
          ))}
        </div>
        <p className="mt-1 text-xs text-zinc-500">BlackSync also tags ai-meeting-booked, ai-callback, ai-transferred and ai-dnc automatically.</p>
      </div>
      <div>
        <div className="mb-1.5 text-xs font-medium text-zinc-700">Fill GHL custom fields</div>
        {data.custom_fields.length === 0 ? (
          <p className="text-xs text-zinc-500">No contact custom fields in this sub-account yet. Add them in GHL → Settings → Custom Fields, then Refresh.</p>
        ) : (
          <div className="divide-y divide-zinc-100 rounded-lg ring-1 ring-zinc-100">
            {resultFields.map((k) => (
              <div key={k} className="flex flex-col gap-1.5 px-3 py-2 sm:flex-row sm:items-center sm:justify-between">
                <span className="text-sm text-zinc-700">{RESULT_LABELS[k] ?? k.replace(/_/g, " ")}</span>
                <Select className="sm:w-72" value={fieldMap[k] ?? ""} aria-label={`GHL field for ${k}`}
                  onChange={(e) => { const n = { ...fieldMap }; if (e.target.value) n[k] = e.target.value; else delete n[k]; setS({ ...s, field_map: n }); }}>
                  <option value="">Don&apos;t write</option>
                  {fieldMap[k] && !fieldsById[fieldMap[k]] && <option value={fieldMap[k]}>{fieldMap[k]}</option>}
                  {data.custom_fields.map((f) => <option key={f.id} value={f.id}>{f.name}</option>)}
                </Select>
              </div>
            ))}
          </div>
        )}
      </div>
      <div className="flex flex-wrap items-center gap-3">
        <Button onClick={() => void save({ transcript_note: s.transcript_note !== false, create_tasks: s.create_tasks !== false,
          task_assignee: s.task_assignee ?? "", tags, field_map: fieldMap })}>Save</Button>
        <Saved m={msg} />
      </div>
    </Step>
  );
}

function WorkflowTriggers({ data, s, setS, save, msg }: {
  data: Overview; s: GhlSettings; setS: (s: GhlSettings) => void; save: (b: Partial<GhlSettings>) => Promise<void>; msg?: { ok: boolean; text: string };
}) {
  const origin = typeof window !== "undefined" ? window.location.origin : "";
  const set = Object.values(s.triggers ?? {}).filter(Boolean).length;
  return (
    <Step n={5} icon={Webhook} title="Calls from GHL workflows (optional)" done={set > 0}
      hint="For things a stage rule can't see, like appointment reminders, calendar no-shows and form fills. Pick which agent handles each.">
      <div className="grid gap-2 sm:grid-cols-2">
        {data.events.map((ev) => (
          <label key={ev} className="flex items-center justify-between gap-3 rounded-lg border border-zinc-200 px-3 py-2 text-sm">
            <span className="text-zinc-700">{EVENT_LABELS[ev] ?? ev}</span>
            <Select className="max-w-[55%]" value={s.triggers?.[ev] ?? ""}
              onChange={(e) => setS({ ...s, triggers: { ...(s.triggers ?? {}), [ev]: e.target.value } })}>
              <option value="">None</option>
              {data.agents.map((a) => <option key={a.id} value={a.id}>{a.name}</option>)}
            </Select>
          </label>
        ))}
      </div>
      <ol className="list-decimal space-y-1 pl-5 text-xs text-zinc-600">
        <li>In GHL → Automation, open the workflow and add the action <b>Custom Webhook</b>.</li>
        <li>Method POST, URL <code className="rounded bg-zinc-100 px-1">{origin}{data.trigger_url}</code></li>
        <li>Header <code className="rounded bg-zinc-100 px-1">Authorization</code> = <code className="rounded bg-zinc-100 px-1">Bearer &lt;your BlackSync API key&gt;</code> (Integrations → API).</li>
        <li>Custom data <code className="rounded bg-zinc-100 px-1">event</code> = one of {data.events.map((e) => <code key={e} className="mx-0.5 rounded bg-zinc-100 px-1">{e}</code>)}.</li>
      </ol>
      <div className="flex flex-wrap items-center gap-3">
        <Button onClick={() => void save({ triggers: s.triggers ?? {} })}>Save</Button>
        <Saved m={msg} />
      </div>
    </Step>
  );
}

function TestStep({ data }: { data: Overview }) {
  const cal = data.agents.find((a) => a.ghl_calendar_id)?.ghl_calendar_id ?? "";
  const [res, setRes] = useState<{ ok: boolean; checks: { check: string; ok: boolean; detail: string }[] } | null>(null);
  const [busy, setBusy] = useState(false);
  return (
    <Step n={6} icon={CheckCircle2} title="Test the connection" done={res?.ok} hint="Reads calendars and open times. Writes nothing to GoHighLevel and places no calls.">
      <div className="flex flex-wrap items-center gap-3">
        <Button variant="secondary" loading={busy} onClick={async () => {
          setBusy(true);
          try { setRes(await post(`/api/integrations/crm/highlevel/ghl/test${cal ? `?calendar_id=${encodeURIComponent(cal)}` : ""}`, {})); } finally { setBusy(false); }
        }}>Run test</Button>
        {res?.checks.map((ch) => <Badge key={ch.check} tone={ch.ok ? "green" : "red"}>{ch.detail}</Badge>)}
      </div>
    </Step>
  );
}
