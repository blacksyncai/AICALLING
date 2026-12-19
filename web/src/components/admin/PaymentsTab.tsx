"use client";

import { CreditCard, ExternalLink } from "lucide-react";
import { useState } from "react";
import useSWR from "swr";
import { Badge, Card, EmptyState, Select, Spinner } from "@/components/ui";
import { fetcher } from "@/lib/api";
import { timeAgo } from "@/lib/utils";

interface Payment {
  id: string;
  created: string;
  amount_cents: number;
  currency: string;
  status: string;
  refunded_cents: number;
  name: string;
  email: string;
  description: string;
  receipt_url: string | null;
  account: { id: string; name: string } | null;
}

const money = (cents: number, cur = "usd") =>
  (cents / 100).toLocaleString(undefined, { style: "currency", currency: cur.toUpperCase() });

/** Admin → Payments: every Stripe charge (BlackSync checkout, payment links, invoices), and whose account it is. */
export function PaymentsTab() {
  const [days, setDays] = useState(60);
  const { data, error } = useSWR<{ items: Payment[]; total_cents: number }>(`/api/admin/stripe-payments?days=${days}`, fetcher);

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center gap-3">
        {data && <span className="text-sm text-zinc-600">Collected: <strong className="text-zinc-900">{money(data.total_cents)}</strong></span>}
        <Select value={String(days)} onChange={(e) => setDays(Number(e.target.value))} className="ml-auto w-40" aria-label="Period">
          <option value="7">Last 7 days</option>
          <option value="30">Last 30 days</option>
          <option value="60">Last 60 days</option>
          <option value="120">Last 120 days</option>
        </Select>
      </div>
      {error ? (
        <Card><EmptyState icon={<CreditCard className="h-5 w-5" />} title="Couldn't load Stripe payments" description={error.message} /></Card>
      ) : !data ? (
        <div className="flex justify-center py-16"><Spinner /></div>
      ) : data.items.length === 0 ? (
        <Card><EmptyState icon={<CreditCard className="h-5 w-5" />} title="No Stripe payments" description="Nothing was charged in this period." /></Card>
      ) : (
        <Card className="divide-y divide-zinc-100 overflow-hidden p-0">
          {data.items.map((p) => (
            <div key={p.id} className="flex flex-col gap-2 p-4 sm:flex-row sm:items-center">
              <div className="min-w-0 flex-1">
                <div className="flex flex-wrap items-center gap-2">
                  <span className="font-semibold text-zinc-900">{money(p.amount_cents, p.currency)}</span>
                  {p.status !== "succeeded" && <Badge tone="red">{p.status}</Badge>}
                  {p.refunded_cents > 0 && <Badge tone="amber">Refunded {money(p.refunded_cents, p.currency)}</Badge>}
                  <span className="text-zinc-800">{p.name || p.email || "Unknown payer"}</span>
                  {p.name && p.email && <span className="text-sm text-zinc-500">{p.email}</span>}
                </div>
                <div className="mt-1 flex flex-wrap gap-x-3 text-xs text-zinc-500">
                  <span>{new Date(p.created).toLocaleString()} ({timeAgo(p.created)})</span>
                  {p.description && <span>{p.description}</span>}
                  {p.account ? <span className="font-medium text-zinc-700">Account: {p.account.name}</span>
                    : <span className="text-amber-700">No BlackSync account matched</span>}
                </div>
              </div>
              {p.receipt_url && (
                <a href={p.receipt_url} target="_blank" rel="noreferrer" className="inline-flex items-center gap-1 text-sm text-brand-700 hover:underline">
                  Receipt <ExternalLink className="h-3.5 w-3.5" />
                </a>
              )}
            </div>
          ))}
        </Card>
      )}
    </div>
  );
}
