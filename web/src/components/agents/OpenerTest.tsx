"use client";

import { FlaskConical, Plus, Trophy, X } from "lucide-react";
import useSWR from "swr";
import { Badge, Button } from "@/components/ui";
import { fetcher } from "@/lib/api";

interface VariantResult {
  variant: number;
  line: string;
  placed: number;
  reached: number;
  conversations: number;
  meetings: number;
  conversation_rate: number | null;
  early_hangup_rate: number | null;
}

const MAX = 3;
const pct = (x: number | null) => (x === null ? "—" : `${Math.round(x * 100)}%`);

/** Agent → Prompt: test other first lines against the main one. Each outbound call picks one at random. */
export function OpenerTest({
  agentId,
  firstMessage,
  variants,
  onChange,
}: {
  agentId: string;
  firstMessage: string;
  variants: string[];
  onChange: (next: string[]) => void;
}) {
  const { data } = useSWR<{ variants: VariantResult[]; leader: number | null; note: string | null }>(
    variants.length ? `/api/agents/${agentId}/openers` : null,
    fetcher,
  );
  const results = new Map((data?.variants ?? []).map((v) => [v.variant, v]));

  if (!variants.length) {
    return (
      <button
        type="button"
        disabled={!firstMessage.trim()}
        onClick={() => onChange([""])}
        title={firstMessage.trim() ? undefined : "Write a first message first"}
        className="inline-flex items-center gap-1.5 rounded-lg px-2.5 py-1.5 text-xs font-medium text-zinc-500 hover:bg-zinc-100 hover:text-zinc-800 disabled:opacity-50"
      >
        <FlaskConical className="h-3.5 w-3.5" /> A/B test another opener
      </button>
    );
  }

  const row = (i: number, line: string, editable: boolean) => {
    const r = results.get(i);
    return (
      <div key={i} className="rounded-xl border border-zinc-200 bg-white p-3">
        <div className="mb-1.5 flex items-center gap-2 text-xs font-medium text-zinc-500">
          <span>{i === 0 ? "Opener A (first message)" : `Opener ${String.fromCharCode(65 + i)}`}</span>
          {data?.leader === i && (
            <Badge tone="green">
              <Trophy className="h-3 w-3" /> Leading
            </Badge>
          )}
          {editable && (
            <button
              type="button"
              onClick={() => onChange(variants.filter((_, j) => j !== i - 1))}
              className="ml-auto rounded p-0.5 text-zinc-400 hover:bg-zinc-100 hover:text-zinc-700"
              aria-label={`Remove opener ${String.fromCharCode(65 + i)}`}
            >
              <X className="h-3.5 w-3.5" />
            </button>
          )}
        </div>
        {editable ? (
          <textarea
            rows={2}
            value={line}
            onChange={(e) => onChange(variants.map((v, j) => (j === i - 1 ? e.target.value : v)))}
            placeholder="Another way to open, e.g. Hi {{first_name}}, it's Maya with Sunrise Roofing. Got a quick second?"
            className="w-full resize-y rounded-lg border border-zinc-200 px-3 py-2 text-sm focus:border-brand-400 focus:outline-none"
          />
        ) : (
          <p className="text-sm text-zinc-700">{line || <span className="text-zinc-400">No first message</span>}</p>
        )}
        {r && r.placed > 0 && (
          <div className="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-xs text-zinc-500">
            <span>{r.reached} answered</span>
            <span>
              <span className="font-semibold text-zinc-800">{pct(r.conversation_rate)}</span> became conversations
            </span>
            <span>{pct(r.early_hangup_rate)} hung up in 15s</span>
            {r.meetings > 0 && <span>{r.meetings} booked</span>}
          </div>
        )}
      </div>
    );
  };

  return (
    <div className="space-y-2 rounded-2xl bg-zinc-50 p-3 ring-1 ring-inset ring-zinc-200">
      <div className="flex items-center gap-2 text-sm font-medium text-zinc-800">
        <FlaskConical className="h-4 w-4 text-brand-600" /> Opener A/B test
        <span className="font-normal text-zinc-500">· each outbound call opens with one of these at random</span>
      </div>
      {row(0, firstMessage, false)}
      {variants.map((v, i) => row(i + 1, v, true))}
      <div className="flex flex-wrap items-center gap-2">
        {variants.length < MAX && (
          <Button size="sm" variant="secondary" onClick={() => onChange([...variants, ""])}>
            <Plus className="h-3.5 w-3.5" /> Add opener
          </Button>
        )}
        <span className="text-xs text-zinc-500">{data?.note ?? "Save to start the test. Results show here as calls come in."}</span>
      </div>
    </div>
  );
}
