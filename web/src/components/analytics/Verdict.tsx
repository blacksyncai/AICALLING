"use client";

import { CheckCircle2, FlaskConical, Info, TriangleAlert } from "lucide-react";
import Link from "next/link";
import useSWR from "swr";
import { Card } from "@/components/ui";
import { fetcher } from "@/lib/api";
import type { Agent } from "@/lib/types";
import { cn } from "@/lib/utils";
import { pct, type Analytics } from "./types";

const NO_PERSON = new Set(["voicemail", "no_answer", "failed", "screened", "in_progress"]);

/** "Is this working?" in one line: what happened, and the one thing to look at next. */
export function Verdict({ data }: { data: Analytics }) {
  const f = data.funnel;
  const reached = Object.entries(data.outcomes).reduce((a, [k, v]) => a + (NO_PERSON.has(k) ? 0 : v), 0);
  const reachRate = pct(reached, f.dialed);
  const perMeeting = f.booked && data.credits_used > 0 ? Math.round(data.credits_used / f.booked) : null;
  const n = (x: number, word: string) => `${x.toLocaleString()} ${word}${x === 1 ? "" : "s"}`;
  const facts = [
    n(f.dialed, "call"),
    `${reachRate}% reached a person`,
    n(f.conversations, "conversation"),
    `${f.booked.toLocaleString()} booked`,
    ...(perMeeting !== null ? [`about ${n(perMeeting, "credit")} per meeting`] : []),
  ].join(" · ");

  let tone: "green" | "amber" | "zinc" = "zinc";
  let headline = "Early days: keep calling to see a clear trend.";
  let hint: string | null = null;
  if (f.booked > 0) {
    tone = "green";
    headline = `It's working: ${f.booked.toLocaleString()} meeting${f.booked === 1 ? "" : "s"} booked.`;
  } else if (f.dialed >= 50 && reachRate < 15) {
    tone = "amber";
    headline = "Few people are picking up.";
    hint = "Try the best calling hours below, fresh numbers in your list, or a local caller ID.";
  } else if (f.conversations >= 10) {
    tone = "amber";
    headline = "People are talking, but nobody has booked yet.";
    hint = "Read a few calls in Call Logs and tighten the agent's ask for a meeting, or test a new opener.";
  }
  const Icon = tone === "green" ? CheckCircle2 : tone === "amber" ? TriangleAlert : Info;

  return (
    <Card className={cn("flex items-start gap-3 p-4 sm:p-5", tone === "green" && "border-emerald-200! bg-emerald-50!", tone === "amber" && "border-amber-200! bg-amber-50!")}>
      <Icon className={cn("mt-0.5 h-5 w-5 shrink-0", tone === "green" ? "text-emerald-600" : tone === "amber" ? "text-amber-600" : "text-zinc-400")} />
      <div className="min-w-0">
        <p className="text-sm font-semibold text-zinc-900">{headline}</p>
        <p className="mt-0.5 text-xs text-zinc-600">{facts}</p>
        {hint && <p className="mt-1 text-xs text-zinc-600">{hint}</p>}
      </div>
    </Card>
  );
}

type OpenerRow = { variant: number; line: string; reached: number; conversation_rate: number | null; early_hangup_rate: number | null; meetings: number };

function AgentOpeners({ agent }: { agent: Agent }) {
  const { data } = useSWR<{ variants: OpenerRow[]; leader: number | null; note: string | null }>(`/api/agents/${agent.id}/openers`, fetcher);
  if (!data) return null;
  const p = (x: number | null) => (x === null ? "—" : `${Math.round(x * 100)}%`);
  return (
    <div className="space-y-2">
      <div className="flex items-center justify-between gap-2">
        <Link href={`/agents/${agent.id}`} className="text-sm font-medium text-zinc-900 hover:text-brand-700">{agent.name}</Link>
        {data.note && <span className="text-xs text-zinc-500">{data.note}</span>}
      </div>
      {data.variants.map((v) => (
        <div key={v.variant} className={cn("rounded-xl border p-3 text-sm", data.leader === v.variant ? "border-emerald-200 bg-emerald-50/50" : "border-zinc-200")}>
          <p className="line-clamp-2 text-zinc-700">
            <span className="mr-1.5 font-semibold text-zinc-900">{String.fromCharCode(65 + v.variant)}.</span>
            {v.line}
          </p>
          <p className="mt-1 text-xs text-zinc-500">
            {v.reached} answered · <span className="font-semibold text-zinc-800">{p(v.conversation_rate)}</span> became conversations · {p(v.early_hangup_rate)} hung up in 15s
            {v.meetings > 0 && ` · ${v.meetings} booked`}
            {data.leader === v.variant && <span className="ml-1 font-semibold text-emerald-700">· Leading</span>}
          </p>
        </div>
      ))}
    </div>
  );
}

/** Opener A/B results for every agent that's testing openers (nothing shows when none are). */
export function OpenerResults() {
  const { data: agents } = useSWR<Agent[]>("/api/agents/", fetcher);
  const testing = (agents ?? []).filter((a) => (a.opener_variants ?? []).length > 0);
  if (!testing.length) return null;
  return (
    <Card className="space-y-4 p-4 sm:p-5">
      <div className="flex items-center gap-2 text-sm font-semibold text-zinc-900">
        <FlaskConical className="h-4 w-4 text-brand-600" /> Opener A/B tests
        <span className="font-normal text-zinc-500">· which first line keeps people on the phone</span>
      </div>
      {testing.map((a) => (
        <AgentOpeners key={a.id} agent={a} />
      ))}
    </Card>
  );
}
