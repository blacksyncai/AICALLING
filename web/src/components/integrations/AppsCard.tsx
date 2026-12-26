"use client";

import { CalendarDays, Mail, Video } from "lucide-react";
import { useSearchParams } from "next/navigation";
import { useEffect, useRef, useState } from "react";
import useSWR from "swr";
import { useToast } from "@/components/toast";
import { Badge, Button, Card, CardHeader, Field, Select, Toggle } from "@/components/ui";
import { del, fetcher, patch, post } from "@/lib/api";

export type AppSettings = {
  minutes?: number; start_hour?: number; end_hour?: number; days?: number[]; video?: string; notice_hours?: number;
  send_followups?: boolean;
};
export type AppRow = {
  key: string; name: string; category: "calendar" | "email" | "meetings"; description: string; enabled: boolean;
  connection: { label: string; status: string; settings: AppSettings } | null;
};

const ICONS = { calendar: CalendarDays, email: Mail, meetings: Video };
const DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
const DEFAULTS: Required<Pick<AppSettings, "minutes" | "start_hour" | "end_hour" | "days" | "video" | "notice_hours">> = {
  minutes: 30, start_hour: 9, end_hour: 17, days: [0, 1, 2, 3, 4], video: "auto", notice_hours: 2,
};

function errText(e: unknown) {
  return e instanceof Error ? e.message : "Something went wrong";
}

/** Sign in with Google / Microsoft / Calendly / Zoom through Nango's popup; returns once saved (or closed). */
export async function connectApp(key: string): Promise<boolean> {
  const { token } = await post<{ token: string }>(`/api/apps/${key}/session`);
  const { default: Nango } = await import("@nangohq/frontend");
  return new Promise((resolve, reject) => {
    let done = false;
    const ui = new Nango().openConnectUI({
      sessionToken: token,
      onEvent: async (event) => {
        if (event.type === "connect") {
          try {
            await post(`/api/apps/${key}/complete`, { connection_id: event.payload.connectionId });
            done = true;
            ui.close();
            resolve(true);
          } catch (e) {
            reject(e);
          }
        }
        if (event.type === "close" && !done) resolve(false);
      },
    });
  });
}

/** Calendars, email and Zoom: connect once, then agents book and follow-ups send through them. */
export function AppsCard() {
  const { data, mutate } = useSWR<{ apps: AppRow[]; nango_enabled: boolean }>("/api/apps", fetcher);
  const toast = useToast();
  const [busy, setBusy] = useState<string | null>(null);
  const asked = useSearchParams().get("connect");
  const started = useRef(false);

  async function connect(app: AppRow) {
    setBusy(app.key);
    try {
      if (await connectApp(app.key)) toast(`${app.name} connected`, "success");
      await mutate();
    } catch (e) {
      toast(errText(e), "error");
    } finally {
      setBusy(null);
    }
  }

  // Sparky's "Connect Google Calendar" links land here with ?connect=<app>: open the sign-in right away.
  useEffect(() => {
    if (!asked || started.current || !data) return;
    const app = data.apps.find((a) => a.key === asked);
    if (app && app.enabled && !app.connection) {
      started.current = true;
      void connect(app);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [asked, data]);

  if (!data) return null;
  const groups: { title: string; keys: AppRow["category"][] }[] = [
    { title: "Calendars", keys: ["calendar"] },
    { title: "Email and meetings", keys: ["email", "meetings"] },
  ];

  return (
    <Card>
      <CardHeader
        title="Calendars, email and Zoom"
        description="Sign in once. Agents book into your own calendar, follow-ups go from your own inbox, and booked meetings get a Zoom link."
      />
      <div className="space-y-5 p-5">
        {groups.map((g) => (
          <div key={g.title}>
            <div className="mb-2 text-xs font-semibold uppercase tracking-wide text-zinc-400">{g.title}</div>
            <div className="divide-y divide-zinc-100 rounded-xl border border-zinc-200">
              {data.apps.filter((a) => g.keys.includes(a.category)).map((a) => (
                <AppItem key={a.key} app={a} busy={busy === a.key} onConnect={() => void connect(a)} onChanged={() => void mutate()} />
              ))}
            </div>
          </div>
        ))}
      </div>
    </Card>
  );
}

function AppItem({ app, busy, onConnect, onChanged }: { app: AppRow; busy: boolean; onConnect: () => void; onChanged: () => void }) {
  const toast = useToast();
  const [open, setOpen] = useState(false);
  const Icon = ICONS[app.category];
  const c = app.connection;
  const hours = app.key === "google_calendar" || app.key === "outlook";

  async function disconnect() {
    if (!confirm(`Disconnect ${app.name}? Agents booking with it will stop booking until you pick another calendar.`)) return;
    try {
      await del(`/api/apps/${app.key}`);
      onChanged();
    } catch (e) {
      toast(errText(e), "error");
    }
  }

  return (
    <div className="p-4">
      <div className="flex items-start gap-3">
        <span className="flex h-9 w-9 shrink-0 items-center justify-center rounded-lg bg-zinc-100 text-zinc-600">
          <Icon className="h-4 w-4" />
        </span>
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-2">
            <span className="text-sm font-medium text-zinc-900">{app.name}</span>
            {c ? <Badge tone="green">Connected{c.label ? ` · ${c.label}` : ""}</Badge> : !app.enabled && <Badge>Coming soon</Badge>}
          </div>
          <p className="mt-0.5 text-xs text-zinc-500">{app.description}</p>
        </div>
        <div className="flex shrink-0 gap-2">
          {c ? (
            <>
              {(hours || app.category === "email") && (
                <Button size="sm" onClick={() => setOpen((v) => !v)}>{open ? "Done" : "Settings"}</Button>
              )}
              <Button size="sm" onClick={() => void disconnect()}>Disconnect</Button>
            </>
          ) : (
            <Button size="sm" variant="primary" disabled={!app.enabled} loading={busy} onClick={onConnect}>Connect</Button>
          )}
        </div>
      </div>
      {c && open && (hours ? <BookingHours app={app} onChanged={onChanged} /> : <EmailSettings app={app} onChanged={onChanged} />)}
    </div>
  );
}

function BookingHours({ app, onChanged }: { app: AppRow; onChanged: () => void }) {
  const toast = useToast();
  const s = { ...DEFAULTS, ...(app.connection?.settings ?? {}) };
  async function save(change: AppSettings) {
    try {
      await patch(`/api/apps/${app.key}/settings`, change);
      onChanged();
    } catch (e) {
      toast(errText(e), "error");
    }
  }
  const hourOpts = Array.from({ length: 25 }, (_, h) => h);
  const label = (h: number) => (h === 0 || h === 24 ? "12 AM" : h === 12 ? "12 PM" : h < 12 ? `${h} AM` : `${h - 12} PM`);
  return (
    <div className="mt-4 grid gap-4 rounded-xl bg-zinc-50 p-4 sm:grid-cols-2">
      <Field label="Meeting length">
        <Select value={s.minutes} onChange={(e) => void save({ minutes: Number(e.target.value) })}>
          {[15, 20, 30, 45, 60, 90].map((m) => <option key={m} value={m}>{m} minutes</option>)}
        </Select>
      </Field>
      <Field label="Video link">
        <Select value={s.video} onChange={(e) => void save({ video: e.target.value })}>
          <option value="auto">Zoom if connected, else none</option>
          <option value="zoom">Zoom</option>
          {app.key === "google_calendar" ? <option value="meet">Google Meet</option> : <option value="teams">Microsoft Teams</option>}
          <option value="none">No video (phone call)</option>
        </Select>
      </Field>
      <Field label="Bookable from">
        <Select value={s.start_hour} onChange={(e) => void save({ start_hour: Number(e.target.value) })}>
          {hourOpts.slice(0, 24).map((h) => <option key={h} value={h}>{label(h)}</option>)}
        </Select>
      </Field>
      <Field label="Until">
        <Select value={s.end_hour} onChange={(e) => void save({ end_hour: Number(e.target.value) })}>
          {hourOpts.slice(1).map((h) => <option key={h} value={h}>{label(h)}</option>)}
        </Select>
      </Field>
      <Field label="Days" className="sm:col-span-2" hint="Agents only offer open time on these days, in the agent's time zone, and never over an existing event.">
        <div className="flex flex-wrap gap-1.5">
          {DAYS.map((d, i) => {
            const on = s.days.includes(i);
            return (
              <button
                key={d}
                type="button"
                onClick={() => void save({ days: on ? s.days.filter((x) => x !== i) : [...s.days, i] })}
                className={on ? "rounded-full bg-zinc-900 px-3 py-1 text-xs font-medium text-white" : "rounded-full bg-white px-3 py-1 text-xs font-medium text-zinc-500 ring-1 ring-zinc-200"}
              >
                {d}
              </button>
            );
          })}
        </div>
      </Field>
      <Field label="Minimum notice">
        <Select value={s.notice_hours} onChange={(e) => void save({ notice_hours: Number(e.target.value) })}>
          {[0, 1, 2, 4, 12, 24, 48].map((h) => <option key={h} value={h}>{h === 0 ? "None" : `${h} hour${h === 1 ? "" : "s"}`}</option>)}
        </Select>
      </Field>
    </div>
  );
}

function EmailSettings({ app, onChanged }: { app: AppRow; onChanged: () => void }) {
  const toast = useToast();
  const on = app.connection?.settings.send_followups !== false;
  return (
    <div className="mt-4 rounded-xl bg-zinc-50 p-4">
      <Toggle
        checked={on}
        label="Send follow-up emails from this inbox"
        description="Follow-ups you approve in Sparky go from this address, so replies come straight to you."
        onChange={async (v) => {
          try {
            await patch(`/api/apps/${app.key}/settings`, { send_followups: v });
            onChanged();
          } catch (e) {
            toast(errText(e), "error");
          }
        }}
      />
    </div>
  );
}
