"use client";

import { Calculator } from "lucide-react";
import useSWR from "swr";
import { fetcher } from "@/lib/api";
import type { Agent } from "@/lib/types";
import { Card, CardHeader, listCls, rowCls } from "./surface";
import { cn } from "@/lib/utils";

type Rates = { phone_minute_fee: number; free_test_minutes: number; min_ai_billable_seconds?: number; cents_per_credit: number };
type AgentRate = { credits_per_minute: number; approx_cents_per_minute: number };

const fmt = (n: number) => (Math.round(n * 100) / 100).toLocaleString(undefined, { maximumFractionDigits: 2 });

function AgentLine({ agent, rates }: { agent: Agent; rates: Rates }) {
  const { data } = useSWR<AgentRate>(`/api/billing/agents/${agent.id}/rate`, fetcher, { revalidateOnFocus: false });
  if (!data) return null;
  const perMin = data.credits_per_minute + rates.phone_minute_fee;
  const cents = perMin * rates.cents_per_credit;
  return (
    <li className={cn("flex items-center justify-between gap-3", rowCls)}>
      <span className="min-w-0 truncate text-zinc-800">{agent.name}</span>
      <span className="shrink-0 text-right text-sm tabular-nums text-zinc-700">
        {fmt(perMin)} credits/min
        {cents > 0 && <span className="ml-1.5 text-xs text-zinc-400">≈ {cents < 100 ? `${(Math.round(cents * 10) / 10).toLocaleString()}¢` : `$${(cents / 100).toFixed(2)}`}</span>}
      </span>
    </li>
  );
}

/** What a phone call costs, per agent, in plain words. */
export function CallCost() {
  const { data: rates } = useSWR<Rates>("/api/billing/rates", fetcher, { revalidateOnFocus: false });
  const { data: agents } = useSWR<Agent[]>("/api/agents/", fetcher);
  if (!rates) return null;
  const shown = (agents ?? []).slice(0, 6);
  const shortCall = rates.min_ai_billable_seconds ?? 10;
  return (
    <Card className="min-w-0">
      <CardHeader
        title={
          <span className="flex items-center gap-2">
            <Calculator className="h-4 w-4 text-zinc-400" /> What a call costs
          </span>
        }
        description="Per minute of a connected phone call. Calls that never connect are free."
      />
      {shown.length > 0 && (
        <ul className={listCls}>
          {shown.map((a) => (
            <AgentLine key={a.id} agent={a} rates={rates} />
          ))}
        </ul>
      )}
      <ul className="mb-4 mt-1 list-disc px-4 pl-9 space-y-1.5 text-xs leading-relaxed text-zinc-500">
        <li>AI time is counted by the second; the phone line by the started minute, the way the carrier bills it. Unanswered and busy calls cost nothing.</li>
        <li>
          Voicemails and calls under {shortCall} seconds only pay the phone line ({fmt(rates.phone_minute_fee)} credits/min).
        </li>
        <li>Testing in the browser is free for the first {rates.free_test_minutes} minutes, then uses the agent&apos;s rate with no phone line fee.</li>
        <li>An agent&apos;s AI model and voice set its rate. Change them in the agent&apos;s Model and Voice tabs.</li>
      </ul>
    </Card>
  );
}
