"use client";

import Link from "next/link";
import useSWR from "swr";
import { Badge, Card, CardHeader, Spinner } from "@/components/ui";
import { fetcher } from "@/lib/api";

interface Alert {
  kind: "low_credits" | "viewed_no_buy" | "checkout_abandoned";
  org_id: string;
  org_name: string;
  at: string;
  message: string;
}

interface TimelineEvent {
  at: string;
  kind: string;
  label: string;
  user: string | null;
  detail: { pack?: string; code?: string; what?: string; amount?: number; status?: string; error?: string | null };
}

const ALERT: Record<Alert["kind"], { label: string; tone: "red" | "amber" | "blue" }> = {
  checkout_abandoned: { label: "Checkout not paid", tone: "red" },
  low_credits: { label: "Low credits", tone: "amber" },
  viewed_no_buy: { label: "Looked, didn't buy", tone: "blue" },
};

const DOT: Record<string, string> = {
  checkout_completed: "bg-emerald-500",
  checkout_abandoned: "bg-red-500",
  checkout_started: "bg-amber-500",
  code_applied: "bg-violet-500",
  credit_pack_selected: "bg-sky-500",
};

function when(iso: string) {
  return new Date(iso).toLocaleString(undefined, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
}

/** Admin dashboard: accounts showing buying signals right now. */
export function SalesAlertsCard() {
  const { data } = useSWR<{ alerts: Alert[] }>("/api/admin/buying-signals", fetcher, { refreshInterval: 60000 });
  if (!data || data.alerts.length === 0) return null;
  return (
    <Card className="mb-6">
      <CardHeader title="Sales alerts" description="Customers close to buying, or about to run out. Last 7 days." />
      <div className="divide-y divide-zinc-100">
        {data.alerts.slice(0, 25).map((a) => (
          <Link key={`${a.kind}-${a.org_id}`} href={`/admin/accounts/${a.org_id}`}
            className="flex flex-wrap items-center gap-3 px-5 py-3 text-sm hover:bg-zinc-50">
            <Badge tone={ALERT[a.kind].tone}>{ALERT[a.kind].label}</Badge>
            <span className="font-medium text-zinc-900">{a.org_name}</span>
            <span className="text-zinc-600">{a.message}</span>
            <span className="ml-auto text-xs text-zinc-400">{when(a.at)}</span>
          </Link>
        ))}
      </div>
    </Card>
  );
}

/** Admin account page: the steps this customer took toward buying credits. */
export function BuyingTimelineCard({ orgId }: { orgId: string }) {
  const { data } = useSWR<{ events: TimelineEvent[] }>(`/api/admin/orgs/${orgId}/buying-timeline`, fetcher);
  return (
    <Card>
      <CardHeader title="Buying activity" description="Logins, billing visits, credit packs and checkouts, last 30 days." />
      {!data ? (
        <div className="flex justify-center py-8"><Spinner /></div>
      ) : data.events.length === 0 ? (
        <p className="px-5 py-6 text-sm text-zinc-500">Nothing yet.</p>
      ) : (
        <ol className="max-h-96 space-y-3 overflow-y-auto px-5 py-4">
          {data.events.map((e, i) => {
            const d = e.detail || {};
            const extra = [d.what || d.pack, d.code && `code ${d.code}`, d.amount != null && `$${d.amount.toFixed(2)}`, d.error]
              .filter(Boolean).join(" · ");
            return (
              <li key={i} className="flex gap-3 text-sm">
                <span className={`mt-1.5 h-2 w-2 shrink-0 rounded-full ${DOT[e.kind] ?? "bg-zinc-300"}`} />
                <div className="min-w-0">
                  <div className="text-zinc-900">{e.label}{extra && <span className="text-zinc-500"> · {extra}</span>}</div>
                  <div className="text-xs text-zinc-400">{when(e.at)}{e.user ? ` · ${e.user}` : ""}</div>
                </div>
              </li>
            );
          })}
        </ol>
      )}
    </Card>
  );
}
