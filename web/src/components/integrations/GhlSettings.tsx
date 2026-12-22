"use client";

import { useEffect, useState } from "react";
import useSWR from "swr";
import { useToast } from "@/components/toast";
import { Button, Card, Field, Input, Notice, Select, Toggle } from "@/components/ui";
import { fetcher, post, put } from "@/lib/api";

type GhlSettings = {
  assigned_user_id?: string; timezone?: string; triggers?: Record<string, string>; tags?: Record<string, string[]>;
  create_tasks?: boolean; task_assignee?: string; field_map?: Record<string, string>; transcript_note?: boolean;
};
type Overview = {
  settings: GhlSettings; events: string[]; location_id: string | null; trigger_url: string; problem: string | null;
  calendars: { id: string; name: string; duration: number; active: boolean }[]; users: { id: string; name: string }[];
};

const EVENT_LABELS: Record<string, string> = {
  new_lead: "New inbound lead", callback_request: "Callback requested", appointment_confirmation: "Appointment confirmation",
  appointment_reminder: "Appointment reminder", no_show: "No-show recovery", reactivation: "Reactivation (needs consent)",
  tag_added: "Tag added", stage_changed: "Pipeline stage changed",
};

/** GoHighLevel: which agent answers each workflow trigger, the calendar's assigned user, and after-call sync extras. */
export function GhlSettingsPanel({ agents }: { agents: { id: string; name: string }[] }) {
  const toast = useToast();
  const { data, mutate } = useSWR<Overview>("/api/integrations/crm/highlevel/ghl", fetcher);
  const [s, setS] = useState<GhlSettings>({});
  const [fields, setFields] = useState("");
  const [busy, setBusy] = useState(false);
  const [test, setTest] = useState<{ ok: boolean; checks: { check: string; ok: boolean; detail: string }[] } | null>(null);

  useEffect(() => {
    if (!data) return;
    setS(data.settings);
    setFields(Object.entries(data.settings.field_map ?? {}).map(([k, v]) => `${k}=${v}`).join("\n"));
  }, [data]);

  if (!data) return null;
  const origin = typeof window !== "undefined" ? window.location.origin : "";

  async function save() {
    setBusy(true);
    try {
      const field_map = Object.fromEntries(fields.split("\n").map((l) => l.split("=").map((x) => x.trim())).filter((p) => p[0] && p[1]));
      await put("/api/integrations/crm/highlevel/ghl", { ...s, field_map });
      await mutate();
      toast("GoHighLevel settings saved");
    } catch (e) {
      toast((e as Error).message, "error");
    } finally {
      setBusy(false);
    }
  }

  async function runTest() {
    setTest(await post("/api/integrations/crm/highlevel/ghl/test", {}));
  }

  return (
    <Card className="space-y-5 p-5">
      <div>
        <h3 className="text-base font-semibold text-zinc-900">GoHighLevel calendar, triggers and sync</h3>
        <p className="text-sm text-zinc-500">
          Agents book into a GoHighLevel calendar (pick it on the agent, under Actions → Booking). GoHighLevel workflows can start calls with a
          Custom Webhook action.
        </p>
      </div>
      {data.problem && <Notice tone="amber">{data.problem}</Notice>}

      <div className="grid gap-4 sm:grid-cols-2">
        <Field label="Assign booked appointments to" hint="Optional. Leave empty to use the calendar's own assignment.">
          <Select value={s.assigned_user_id ?? ""} onChange={(e) => setS({ ...s, assigned_user_id: e.target.value })}>
            <option value="">Calendar default</option>
            {data.users.map((u) => <option key={u.id} value={u.id}>{u.name}</option>)}
          </Select>
        </Field>
        <Field label="Callback tasks go to" hint="Who gets the GHL task when someone asks for a callback.">
          <Select value={s.task_assignee ?? ""} onChange={(e) => setS({ ...s, task_assignee: e.target.value })}>
            <option value="">Unassigned</option>
            {data.users.map((u) => <option key={u.id} value={u.id}>{u.name}</option>)}
          </Select>
        </Field>
      </div>

      <div className="space-y-2">
        <div className="text-sm font-medium text-zinc-800">Which agent calls for each workflow trigger</div>
        <div className="grid gap-2 sm:grid-cols-2">
          {data.events.map((ev) => (
            <label key={ev} className="flex items-center justify-between gap-3 rounded-lg border border-zinc-200 px-3 py-2 text-sm">
              <span className="text-zinc-700">{EVENT_LABELS[ev] ?? ev}</span>
              <Select className="max-w-[55%]" value={s.triggers?.[ev] ?? ""}
                onChange={(e) => setS({ ...s, triggers: { ...(s.triggers ?? {}), [ev]: e.target.value } })}>
                <option value="">None</option>
                {agents.map((a) => <option key={a.id} value={a.id}>{a.name}</option>)}
              </Select>
            </label>
          ))}
        </div>
        <p className="text-xs text-zinc-500">
          In a GoHighLevel workflow add <b>Custom Webhook</b>: POST <code>{origin}{data.trigger_url}</code>, header{" "}
          <code>Authorization: Bearer &lt;your BlackSync API key&gt;</code>, and a custom data field <code>event</code> (e.g.{" "}
          <code>no_show</code>). Duplicate webhooks never call twice; calls wait for the contact&apos;s local calling hours.
        </p>
      </div>

      <div className="grid gap-4 sm:grid-cols-2">
        <Toggle label="Add the full transcript as a note" checked={s.transcript_note !== false}
          onChange={(v) => setS({ ...s, transcript_note: v })} />
        <Toggle label="Create a task when someone asks for a callback" checked={s.create_tasks !== false}
          onChange={(v) => setS({ ...s, create_tasks: v })} />
      </div>
      <Field label="Extracted fields → GHL custom fields" hint="One per line: extracted_field=contact.custom_field_key (e.g. coverage_interest=contact.coverage_interest).">
        <textarea className="min-h-[72px] w-full rounded-lg border border-zinc-200 p-2 font-mono text-xs" value={fields} onChange={(e) => setFields(e.target.value)} />
      </Field>
      <Field label="Extra tags when a call is booked" hint="Comma-separated. Calls also tag ai-meeting-booked, ai-callback, ai-transferred and ai-dnc.">
        <Input value={(s.tags?.meeting_booked ?? []).join(", ")}
          onChange={(e) => setS({ ...s, tags: { ...(s.tags ?? {}), meeting_booked: e.target.value.split(",").map((x) => x.trim()).filter(Boolean) } })} />
      </Field>

      <div className="flex flex-wrap items-center gap-2">
        <Button onClick={() => void save()} loading={busy}>Save</Button>
        <Button variant="secondary" onClick={() => void runTest()}>Test connection</Button>
        {test && <span className={test.ok ? "text-sm text-emerald-700" : "text-sm text-red-600"}>{test.checks.map((c) => c.detail).join(" · ")}</span>}
      </div>
    </Card>
  );
}
