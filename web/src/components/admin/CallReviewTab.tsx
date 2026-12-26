"use client";

import { ArrowUpRight, ShieldCheck, Stethoscope } from "lucide-react";
import { useState } from "react";
import useSWR from "swr";
import {
  Badge,
  Button,
  Card,
  EmptyState,
  Select,
  Spinner,
} from "@/components/ui";
import { fetcher } from "@/lib/api";
import { switchOrg } from "@/lib/session";
import { timeAgo } from "@/lib/utils";

interface Example {
  call_id: string;
  account: string;
  account_id: string;
  agent: string;
  outcome: string | null;
  at: string | null;
  quote: string;
}

interface Issue {
  issue: string;
  title: string;
  why: string;
  count: number;
  examples: Example[];
}

interface Report {
  generated_at: string;
  window_hours: number;
  calls_with_a_conversation: number;
  calls_flagged: number;
  flag_rate: number;
  issues: Issue[];
  worst_agents: { account: string; agent: string; issues: number }[];
  dial_health?: DialHealth;
}

interface DialHealth {
  placed: number;
  failed: number;
  answered: number;
  failed_rate: number;
  answer_rate: number;
  top_failure_reasons: { reason: string; count: number }[];
  carrier_errors?: { reason: string; count: number }[];
  campaigns: {
    account: string;
    campaign: string;
    placed: number;
    failed: number;
    answered: number;
    failed_rate: number;
  }[];
}

const pct = (x: number) => `${Math.round(x * 100)}%`;

function DialHealthCard({ d }: { d: DialHealth }) {
  if (!d.placed) return null;
  const bad = d.campaigns.filter((c) => c.failed_rate >= 0.15);
  return (
    <Card className="p-4">
      <div className="flex flex-wrap items-baseline gap-x-6 gap-y-1">
        <span className="text-xs font-medium uppercase tracking-wide text-zinc-500">
          Dialing
        </span>
        <span className="text-sm text-zinc-700">
          <span className="font-semibold text-zinc-900">{d.placed}</span> placed
        </span>
        <span className="text-sm text-zinc-700">
          <span className="font-semibold text-zinc-900">
            {pct(d.answer_rate)}
          </span>{" "}
          reached a person
        </span>
        <span
          className={
            d.failed_rate >= 0.15
              ? "text-sm font-medium text-red-600"
              : "text-sm text-zinc-700"
          }
        >
          <span className="font-semibold">{pct(d.failed_rate)}</span> failed to
          connect
        </span>
      </div>
      {d.top_failure_reasons.length > 0 && (
        <div className="mt-2 flex flex-wrap gap-2">
          {d.top_failure_reasons.map((r) => (
            <Badge key={r.reason} tone="gray">
              {r.reason} · {r.count}
            </Badge>
          ))}
        </div>
      )}
      {(d.carrier_errors ?? []).length > 0 && (
        <div className="mt-2 space-y-0.5 text-xs text-zinc-500">
          {(d.carrier_errors ?? []).map((r) => (
            <div key={r.reason}>
              Carrier said:{" "}
              <span className="font-mono text-zinc-700">{r.reason}</span> ·{" "}
              {r.count}
            </div>
          ))}
        </div>
      )}
      {bad.length > 0 && (
        <div className="mt-3 space-y-1 text-sm">
          {bad.slice(0, 5).map((c) => (
            <div
              key={c.account + c.campaign}
              className="flex flex-wrap gap-x-2 text-zinc-600"
            >
              <span className="font-medium text-zinc-800">{c.campaign}</span>
              <span>· {c.account}</span>
              <span className="text-red-600">
                {c.failed} of {c.placed} failed ({pct(c.failed_rate)})
              </span>
            </div>
          ))}
        </div>
      )}
    </Card>
  );
}

/** Admin → Call review: failure patterns found in recent transcripts (nightly, or scanned on demand). */
export function CallReviewTab() {
  const [hours, setHours] = useState(0);
  const { data, error, isValidating } = useSWR<Report>(
    `/api/admin/call-review?hours=${hours}`,
    fetcher,
    {
      keepPreviousData: true,
      revalidateOnFocus: false,
    },
  );

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center gap-3">
        <div className="text-sm text-zinc-600">
          {data ? (
            <>
              <span className="font-semibold text-zinc-900">
                {data.calls_flagged}
              </span>{" "}
              of {data.calls_with_a_conversation} calls with a conversation had
              an issue ({Math.round(data.flag_rate * 100)}%) ·{" "}
              {hours
                ? "scanned now"
                : `nightly report, ${timeAgo(data.generated_at)}`}
            </>
          ) : (
            "Reading transcripts…"
          )}
        </div>
        <div className="ml-auto flex items-center gap-2">
          {isValidating && <Spinner />}
          <Select
            value={String(hours)}
            onChange={(e) => setHours(Number(e.target.value))}
            aria-label="Time range"
            className="w-44"
          >
            <option value="0">Last night&apos;s report</option>
            <option value="6">Last 6 hours (now)</option>
            <option value="24">Last 24 hours (now)</option>
            <option value="168">Last 7 days (now)</option>
          </Select>
        </div>
      </div>

      {error ? (
        <Card>
          <EmptyState
            icon={<Stethoscope className="h-5 w-5" />}
            title="Couldn't run the review"
            description={error.message}
          />
        </Card>
      ) : !data ? (
        <div className="flex justify-center py-16">
          <Spinner />
        </div>
      ) : data.issues.length === 0 ? (
        <>
          {data.dial_health && <DialHealthCard d={data.dial_health} />}
          <Card>
            <EmptyState
              icon={<ShieldCheck className="h-5 w-5" />}
              title="No issues found"
              description="Calls in this window look clean: no hang-ups on talking leads, failed bookings or transfers, or loops."
            />
          </Card>
        </>
      ) : (
        <>
          {data.dial_health && <DialHealthCard d={data.dial_health} />}
          {data.worst_agents.length > 0 && (
            <Card className="p-4">
              <div className="mb-2 text-xs font-medium uppercase tracking-wide text-zinc-500">
                Agents with the most issues
              </div>
              <div className="flex flex-wrap gap-2">
                {data.worst_agents.slice(0, 6).map((a) => (
                  <Badge key={a.account + a.agent} tone="amber">
                    {a.agent} · {a.account} · {a.issues}
                  </Badge>
                ))}
              </div>
            </Card>
          )}
          {data.issues.map((i) => (
            <IssueCard key={i.issue} issue={i} />
          ))}
        </>
      )}
    </div>
  );
}

function IssueCard({ issue: i }: { issue: Issue }) {
  const [opening, setOpening] = useState<string | null>(null);
  return (
    <Card className="overflow-hidden p-0">
      <div className="flex items-center gap-2 border-b border-zinc-100 px-4 py-3">
        <span className="font-semibold text-zinc-900">{i.title}</span>
        <Badge tone="red">{i.count}</Badge>
        <span className="hidden text-sm text-zinc-500 sm:inline">{i.why}</span>
      </div>
      <div className="divide-y divide-zinc-100">
        {i.examples.map((e) => (
          <div
            key={e.call_id}
            className="flex flex-col gap-2 px-4 py-3 sm:flex-row sm:items-center"
          >
            <div className="min-w-0 flex-1">
              {e.quote && (
                <p className="truncate text-sm italic text-zinc-800">
                  &ldquo;{e.quote}&rdquo;
                </p>
              )}
              <div className="mt-1 flex flex-wrap gap-x-3 text-xs text-zinc-500">
                <span className="font-medium text-zinc-700">{e.account}</span>
                <span>{e.agent}</span>
                {e.outcome && <span>{e.outcome.replace(/_/g, " ")}</span>}
                {e.at && <span>{timeAgo(e.at)}</span>}
              </div>
            </div>
            <Button
              size="sm"
              variant="secondary"
              disabled={opening === e.call_id || !e.account_id}
              onClick={async () => {
                setOpening(e.call_id);
                await switchOrg(e.account_id, `/calls/${e.call_id}`);
              }}
            >
              Open call <ArrowUpRight className="h-3.5 w-3.5" />
            </Button>
          </div>
        ))}
      </div>
    </Card>
  );
}
