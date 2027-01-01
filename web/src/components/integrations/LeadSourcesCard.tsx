"use client";

import { useState } from "react";
import useSWR from "swr";
import { Copy, Plus } from "lucide-react";
import { useToast } from "@/components/toast";
import { Badge, Button, Card, CardHeader, Select } from "@/components/ui";
import { api, fetcher } from "@/lib/api";
import type { Agent } from "@/lib/types";

interface LeadSource {
  id: string;
  source: string;
  name: string;
  url: string;
  agent_id: string | null;
  active: boolean;
  received: number;
  last_received_at: string | null;
  last_error: string | null;
  key: string | null;
}

interface LeadSources {
  sources: LeadSource[];
  kinds: { key: string; name: string }[];
}

export function LeadSourcesCard({ canEdit }: { canEdit: boolean }) {
  const { data, mutate } = useSWR<LeadSources>("/api/lead-sources", fetcher);
  const { data: agents } = useSWR<Agent[]>("/api/agents/", fetcher);
  const toast = useToast();
  const [kind, setKind] = useState("zillow");
  const [busy, setBusy] = useState(false);
  const origin = typeof window !== "undefined" ? window.location.origin : "";

  async function run(fn: () => Promise<unknown>, done?: string) {
    setBusy(true);
    try {
      await fn();
      await mutate();
      if (done) toast(done);
    } catch (e) {
      toast(e instanceof Error ? e.message : "Something went wrong");
    } finally {
      setBusy(false);
    }
  }

  const patch = (id: string, body: object, done?: string) =>
    run(() => api(`/api/lead-sources/${id}`, { method: "PATCH", body: JSON.stringify(body) }), done);

  return (
    <Card>
      <CardHeader
        title="Lead sources"
        description="Zillow, Google Ads, your website forms or any lead provider: each new lead is called by your agent within seconds, one by one as they come in."
        action={
          canEdit ? (
            <div className="flex items-center gap-2">
              <Select value={kind} onChange={(e) => setKind(e.target.value)} className="h-8 text-xs">
                {(data?.kinds ?? []).map((k) => (
                  <option key={k.key} value={k.key}>{k.name}</option>
                ))}
              </Select>
              <Button size="sm" loading={busy}
                onClick={() => run(() => api("/api/lead-sources", { method: "POST", body: JSON.stringify({ source: kind }) }), "Lead source added")}>
                <Plus className="h-3.5 w-3.5" /> Add
              </Button>
            </div>
          ) : undefined
        }
      />
      <div className="divide-y divide-zinc-100">
        {(data?.sources ?? []).map((s) => (
          <div key={s.id} className="space-y-2 p-5">
            <div className="flex flex-wrap items-center gap-2">
              <span className="text-sm font-medium text-zinc-900">{s.name}</span>
              {!s.active && <Badge tone="gray">Paused</Badge>}
              {s.active && !s.agent_id && <Badge tone="amber">Pick an agent</Badge>}
              <span className="ml-auto text-xs text-zinc-500">
                {s.received} lead{s.received === 1 ? "" : "s"} received
                {s.last_received_at ? `, last ${new Date(s.last_received_at).toLocaleString()}` : ""}
              </span>
            </div>
            <div className="flex items-center gap-2">
              <code className="min-w-0 flex-1 truncate rounded bg-zinc-100 px-2 py-1 text-xs text-zinc-700">{origin}{s.url}</code>
              <Button size="sm" variant="secondary"
                onClick={() => { void navigator.clipboard.writeText(origin + s.url); toast("Lead URL copied"); }}>
                <Copy className="h-3.5 w-3.5" /> Copy
              </Button>
            </div>
            {s.key && (
              <div className="flex items-center gap-2">
                <span className="text-xs text-zinc-500">Google Ads key</span>
                <code className="min-w-0 flex-1 truncate rounded bg-zinc-100 px-2 py-1 text-xs text-zinc-700">{s.key}</code>
                <Button size="sm" variant="secondary"
                  onClick={() => { void navigator.clipboard.writeText(s.key ?? ""); toast("Key copied"); }}>
                  <Copy className="h-3.5 w-3.5" /> Copy
                </Button>
              </div>
            )}
            {canEdit && (
              <div className="flex flex-wrap items-center gap-2">
                <Select value={s.agent_id ?? ""} className="h-8 max-w-xs text-xs"
                  onChange={(e) => patch(s.id, { agent_id: e.target.value || null }, "Agent saved")}>
                  <option value="">Agent that calls these leads…</option>
                  {(agents ?? []).map((a) => (
                    <option key={a.id} value={a.id}>{a.name}</option>
                  ))}
                </Select>
                <Button size="sm" variant="secondary" disabled={busy} onClick={() => patch(s.id, { active: !s.active }, s.active ? "Paused" : "Resumed")}>
                  {s.active ? "Pause" : "Resume"}
                </Button>
                <Button size="sm" variant="secondary" disabled={busy}
                  onClick={() => confirm("Make a new URL? The old one stops working right away.") && patch(s.id, { new_url: true }, "New URL made")}>
                  New URL
                </Button>
                <Button size="sm" variant="ghost" disabled={busy}
                  onClick={() => confirm(`Remove ${s.name}?`) && run(() => api(`/api/lead-sources/${s.id}`, { method: "DELETE" }), "Removed")}>
                  Remove
                </Button>
              </div>
            )}
            {s.last_error && <p className="text-xs text-amber-700">Last lead: {s.last_error}</p>}
          </div>
        ))}
        <div className="space-y-3 p-5 text-xs leading-relaxed text-zinc-600">
          <div>
            <div className="mb-1 text-sm font-medium text-zinc-900">Zillow</div>
            <p>
              Best: if your CRM gets your Zillow leads (Follow Up Boss, Lofty, BoldTrail, Sierra and others), connect that CRM above
              and turn on speed-to-lead. Otherwise add a <strong className="font-medium text-zinc-800">Zillow</strong> source, pick an agent,
              and in Zapier use the <strong className="font-medium text-zinc-800">Zillow Tech Connect</strong> new-lead trigger with{" "}
              <strong className="font-medium text-zinc-800">Webhooks by Zapier → POST</strong> to its URL.
            </p>
          </div>
          <div>
            <div className="mb-1 text-sm font-medium text-zinc-900">Google Ads (PPC)</div>
            <p>
              Lead form assets: add a <strong className="font-medium text-zinc-800">Google Ads lead forms</strong> source and pick an agent.
              In Google Ads open the lead form, under <strong className="font-medium text-zinc-800">Lead delivery → Webhook integration</strong>{" "}
              paste the URL, type <strong className="font-medium text-zinc-800">blacksync</strong> as the key, then press <strong className="font-medium text-zinc-800">Send test data</strong>. Test leads show as
              received here and are never called. Ads that send people to your own landing page: use a website form source below.
            </p>
          </div>
          <div>
            <div className="mb-1 text-sm font-medium text-zinc-900">Website, landing pages and everything else</div>
            <p>
              Add a <strong className="font-medium text-zinc-800">Website or landing page form</strong> (or Other) source and send each
              submission to its URL: your form builder&apos;s webhook setting, or a Zapier or Make step. Any fields work; we find the name,
              phone and email.
            </p>
          </div>
          <p className="mt-2 text-zinc-500">
            Calls follow the lead&apos;s calling hours and your do-not-call list, and a lead sent twice is only called once. Keep the URL private:
            anyone with it can add leads.
          </p>
        </div>
      </div>
    </Card>
  );
}
