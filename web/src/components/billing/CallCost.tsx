"use client";

import { Calculator } from "lucide-react";
import useSWR from "swr";
import { fetcher } from "@/lib/api";
import type { Agent } from "@/lib/types";
import { Card, CardHeader, listCls, rowCls } from "./surface";
import { cn } from "@/lib/utils";

type Rates = { phone_minute_fee: number; free_test_minutes: number; min_ai_billable_seconds?: number; lowest_credits_per_minute?: number | null };
type AgentRate = { credits_per_minute: number };

const fmt = (n: number) => (Math.round(n * 100) / 100).toLocaleString(undefined, { minimumFractionDigits: 1, maximumFractionDigits: 2 });

function AgentLine({ agent }: { agent: Agent }) {
  const { data } = useSWR<AgentRate>(`/api/billing/agents/${agent.id}/rate`, fetcher, { revalidateOnFocus: false });
  if (!data) return null;
  return (
    <li className={cn("flex items-center justify-between gap-3", rowCls)}>
      <span className="min-w-0 truncate text-zinc-800">{agent.name}</span>
      <span className="shrink-0 text-right text-sm tabular-nums text-zinc-700">{fmt(data.credits_per_minute)} credits/min</span>
    </li>
  );
}

/** What a phone call costs, in credits: leads with the lowest rate, then each agent's own. */
export function CallCost() {
  const { data: rates } = useSWR<Rates>("/api/billing/rates", fetcher, { revalidateOnFocus: false });
  const { data: agents } = useSWR<Agent[]>("/api/agents/", fetcher);
  if (!rates) return null;
  const shown = (agents ?? []).slice(0, 6);
  const shortCall = rates.min_ai_billable_seconds ?? 10;
  const lowest = rates.lowest_credits_per_minute;
  return (
    <Card className="min-w-0">
      <CardHeader
        title={
          <span className="flex items-center gap-2">
            <Calculator className="h-4 w-4 text-zinc-400" /> What a call costs
          </span>
        }
        description="Calls that never connect are free."
      />
      {lowest != null && (
        <div className="px-6 pt-4">
          <p className="font-display text-3xl font-semibold tracking-tight text-zinc-900">
            From {fmt(lowest)} <span className="text-base font-medium text-zinc-500">credits/min</span>
          </p>
          <p className="mt-0.5 text-xs text-zinc-500">On our lightest AI model. Each agent&apos;s rate depends on its model and voice.</p>
        </div>
      )}
      {shown.length > 0 && (
        <>
          <p className="px-6 pt-4 text-xs font-medium uppercase tracking-wide text-zinc-400">Your agents</p>
          <ul className={listCls}>
            {shown.map((a) => (
              <AgentLine key={a.id} agent={a} />
            ))}
          </ul>
        </>
      )}
      <ul className="mb-4 mt-1 list-disc space-y-1.5 px-4 pl-9 text-xs leading-relaxed text-zinc-500">
        <li>Unanswered and busy calls cost nothing. AI time is counted by the second.</li>
        <li>
          Phone calls add {fmt(rates.phone_minute_fee)} credits per started minute for the phone line. Voicemails and calls under{" "}
          {shortCall} seconds only pay the phone line.
        </li>
        <li>Testing in the browser is free for the first {rates.free_test_minutes} minutes, then uses the agent&apos;s rate with no phone line.</li>
        <li>Change an agent&apos;s rate by picking a different model in its Model tab.</li>
      </ul>
    </Card>
  );
}
