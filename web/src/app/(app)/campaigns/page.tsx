"use client";

import { Check, Clock, Infinity as InfinityIcon, Megaphone, Pause, PhoneIncoming, PhoneOutgoing, Play, Plus, Sparkles } from "lucide-react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useState } from "react";
import useSWR from "swr";
import { describeWindow } from "@/components/campaigns/CallingRules";
import { useToast } from "@/components/toast";
import { Badge, Button, Card, EmptyState, Field, Input, Modal, PageHeader, Select, Spinner, Textarea } from "@/components/ui";
import { fetcher, post } from "@/lib/api";
import type { Agent, Campaign, MyPhoneNumbers } from "@/lib/types";
import { CAMPAIGN_TONE, timeAgo } from "@/lib/utils";



type Kind = "outbound" | "always_on" | "inbound";
interface Plan { retry_schedule: number[]; call_window_start: string; call_window_end: string; call_days: number[]; retry_caller_policy: string; summary: string[]; understood: boolean }

const PLAN_EXAMPLE = "Call new leads right away. If no answer, try again 4 hours later, then twice a day for 3 days, then once a day for a week. Weekdays and Saturday, 9am to 7pm. Use a different number each time.";

function NewCampaignModal({ open, onClose, agents }: { open: boolean; onClose: () => void; agents: Agent[] }) {
  const router = useRouter();
  const toast = useToast();
  const [kind, setKind] = useState<Kind>("outbound");
  const [name, setName] = useState("");
  const [agentId, setAgentId] = useState("");
  const [numberId, setNumberId] = useState("");
  const [busy, setBusy] = useState(false);
  const [wish, setWish] = useState("");
  const [plan, setPlan] = useState<Plan | null>(null);
  const [planning, setPlanning] = useState(false);
  const { data: phones } = useSWR<MyPhoneNumbers>(open ? "/api/phone-numbers" : null, fetcher);
  const numbers = phones?.numbers ?? [];
  const noNumber = kind === "inbound" && !!phones && numbers.length === 0;

  async function buildPlan() {
    setPlanning(true);
    try {
      setPlan(await post<Plan>("/api/campaigns/plan", { text: wish }));
    } catch (err) {
      toast((err as Error).message, "error");
    } finally {
      setPlanning(false);
    }
  }

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    try {
      let rules = {};
      if (kind === "always_on") {
        const p = plan ?? await post<Plan>("/api/campaigns/plan", { text: wish });
        const { summary: _s, understood: _u, ...settings } = p;
        void _s; void _u;
        rules = { ...settings, always_on: true };
      }
      const c = await post<Campaign>("/api/campaigns/", {
        name, agent_id: agentId || agents[0]?.id || null, direction: kind === "inbound" ? "inbound" : "outbound",
        ...(kind === "inbound" ? { phone_number_id: numberId || numbers[0]?.id } : {}),
        ...rules,
      });
      router.push(`/campaigns/${c.id}`);
    } catch (err) {
      toast((err as Error).message, "error");
      setBusy(false);
    }
  }

  const tile = (on: boolean) =>
    `relative flex flex-1 items-start gap-3 rounded-xl border p-3 text-left transition-colors ${on ? "border-brand-500 bg-brand-50/60 ring-1 ring-brand-500" : "border-zinc-200 hover:border-zinc-300"}`;

  return (
    <Modal open={open} onClose={onClose} title="New campaign" wide>
      <form onSubmit={submit} className="space-y-4">
        <div className="grid gap-2 sm:grid-cols-3">
          <button type="button" className={tile(kind === "outbound")} onClick={() => setKind("outbound")}>
            <PhoneOutgoing className="mt-0.5 h-4 w-4 shrink-0 text-brand-600" />
            <span>
              <span className="block text-sm font-medium text-zinc-900">Standard</span>
              <span className="block text-xs text-zinc-500">Call through one list with retries, then it finishes.</span>
            </span>
          </button>
          <button type="button" className={tile(kind === "always_on")} onClick={() => setKind("always_on")}>
            <InfinityIcon className="mt-0.5 h-4 w-4 shrink-0 text-brand-600" />
            <span>
              <span className="flex items-center gap-1.5 text-sm font-medium text-zinc-900">Always-on <span className="rounded-full bg-brand-600 px-1.5 py-px text-[10px] font-semibold uppercase tracking-wide text-white">New</span></span>
              <span className="block text-xs text-zinc-500">One campaign that never ends. Keep adding leads.</span>
            </span>
          </button>
          <button type="button" className={tile(kind === "inbound")} onClick={() => setKind("inbound")}>
            <PhoneIncoming className="mt-0.5 h-4 w-4 shrink-0 text-brand-600" />
            <span>
              <span className="block text-sm font-medium text-zinc-900">Inbound</span>
              <span className="block text-xs text-zinc-500">Your agent answers calls to your number.</span>
            </span>
          </button>
        </div>

        {kind === "always_on" && (
          <div className="rounded-xl border border-brand-100 bg-brand-50/40 p-4">
            <div className="text-sm font-semibold text-zinc-900">How always-on works</div>
            <ol className="mt-2 space-y-1.5 text-sm text-zinc-700">
              {[
                ["Make it once.", "One campaign for one kind of lead, e.g. all your expireds. No more new campaign for every 20 leads."],
                ["Add leads whenever you get them.", "Upload a list, add contacts, or send them from your CRM. New leads get their first call within a minute (inside calling hours)."],
                ["Every lead gets the same follow-up.", "Older leads keep getting redialed on your plan below, side by side with the new ones. It never runs out and stops."],
              ].map(([b, t], i) => (
                <li key={i} className="flex gap-2.5">
                  <span className="flex h-5 w-5 shrink-0 items-center justify-center rounded-full bg-brand-600 text-[11px] font-semibold text-white">{i + 1}</span>
                  <span><strong className="font-medium text-zinc-900">{b}</strong> {t}</span>
                </li>
              ))}
            </ol>
            <div className="mt-4">
              <Field label="Describe your follow-up in your own words" hint="How often to call each lead, for how long, and when. Leave it empty for a proven default.">
                <Textarea rows={3} value={wish} onChange={(e) => { setWish(e.target.value); setPlan(null); }} placeholder={PLAN_EXAMPLE} />
              </Field>
              <div className="mt-2 flex flex-wrap items-center gap-2">
                <Button type="button" size="sm" loading={planning} onClick={() => void buildPlan()}>
                  <Sparkles className="h-3.5 w-3.5" /> {plan ? "Rebuild my plan" : "Build my plan"}
                </Button>
                {!wish.trim() && <button type="button" className="text-xs text-zinc-500 underline" onClick={() => setWish(PLAN_EXAMPLE)}>Use the example</button>}
              </div>
              {plan && (
                <div className="mt-3 rounded-lg border border-zinc-200 bg-white p-3">
                  {!plan.understood && <p className="mb-2 text-xs text-amber-700">Couldn&apos;t read that just now, so this is the default plan. You can change it on the campaign page.</p>}
                  <ul className="space-y-1 text-sm text-zinc-700">
                    {plan.summary.map((l) => <li key={l} className="flex gap-2"><Check className="mt-0.5 h-3.5 w-3.5 shrink-0 text-emerald-600" />{l}</li>)}
                  </ul>
                </div>
              )}
            </div>
          </div>
        )}

        <Field label="Campaign name">
          <Input value={name} onChange={(e) => setName(e.target.value)}
                 placeholder={kind === "inbound" ? "Front desk — after hours" : kind === "always_on" ? "Expireds — always on" : "Q4 outbound — expired listings"} required autoFocus />
        </Field>
        <Field label="Agent" hint={kind === "inbound" ? "The agent that answers every call." : "The agent that will place every call in this campaign."}>
          <Select value={agentId || agents[0]?.id || ""} onChange={(e) => setAgentId(e.target.value)} required>
            {agents.map((a) => (
              <option key={a.id} value={a.id}>
                {a.name}
              </option>
            ))}
          </Select>
        </Field>
        {kind === "inbound" &&
          (noNumber ? (
            <div className="rounded-xl border border-amber-200 bg-amber-50 p-3 text-sm text-amber-900">
              <div className="font-medium">You need your own phone number for inbound.</div>
              <p className="mt-0.5 text-xs">
                Calls have to come in somewhere — the shared platform line can&apos;t answer for you. Get a number, then forward your business line to it (we&apos;ll show you how for
                Verizon, AT&amp;T, T-Mobile and more).
              </p>
              <Link href="/phone-numbers" className="mt-2 inline-flex text-xs font-semibold underline">
                Get a phone number →
              </Link>
            </div>
          ) : (
            <Field label="Number to answer">
              <Select value={numberId || numbers[0]?.id || ""} onChange={(e) => setNumberId(e.target.value)} required>
                {numbers.map((n) => (
                  <option key={n.id} value={n.id}>
                    {n.number}
                    {n.label ? ` · ${n.label}` : ""}
                  </option>
                ))}
              </Select>
            </Field>
          ))}
        {agents.length === 0 && (
          <p className="text-xs text-amber-700">
            You need an agent first — <Link href="/agents" className="underline">create one</Link>.
          </p>
        )}
        <div className="flex justify-end gap-2">
          <Button type="button" onClick={onClose}>
            Cancel
          </Button>
          <Button variant="primary" loading={busy} disabled={!name.trim() || agents.length === 0 || noNumber || (kind === "inbound" && !phones)}>
            {kind === "inbound" ? "Create inbound campaign" : kind === "always_on" ? "Create & add first leads" : "Create & add leads"}
          </Button>
        </div>
      </form>
    </Modal>
  );
}

/** Plain status words for the campaign list. */
const STATUS_LABEL: Record<string, string> = { draft: "Draft", running: "Running", paused: "Paused", completed: "Finished", cancelled: "Stopped" };

export default function CampaignsPage() {
  const { data, error, mutate } = useSWR<{ campaigns: Campaign[] }>("/api/campaigns/", fetcher, { refreshInterval: 10000 });
  const listToast = useToast();
  const [pausing, setPausing] = useState<string | null>(null);
  // Pausing is safe from the list; resuming opens the campaign so its checks (credits, hours, number) run there.
  const pause = async (c: Campaign) => {
    setPausing(c.id);
    try {
      await post(`/api/campaigns/${c.id}/pause`);
      await mutate();
      listToast("Campaign paused");
    } catch (e) {
      listToast((e as Error).message, "error");
    } finally {
      setPausing(null);
    }
  };
  const progress = (c: Campaign) => {
    const done = c.leads_dialed ?? c.total_dialed;
    return { done, pct: c.total_targets ? Math.min(100, Math.round((done / c.total_targets) * 100)) : 0 };
  };
  const action = (c: Campaign) =>
    c.status === "running" ? (
      <Button size="sm" onClick={() => void pause(c)} loading={pausing === c.id}>
        {pausing !== c.id && <Pause className="h-3.5 w-3.5" />} Pause
      </Button>
    ) : c.status === "paused" || c.status === "draft" ? (
      <Link href={`/campaigns/${c.id}`} className="inline-flex h-8 items-center gap-1.5 whitespace-nowrap rounded-lg border border-zinc-200 bg-white px-3 text-xs font-medium text-zinc-800 hover:bg-zinc-50">
        <Play className="h-3.5 w-3.5" /> {c.status === "paused" ? "Resume" : "Start"}
      </Link>
    ) : null;
  const { data: agents } = useSWR<Agent[]>("/api/agents/", fetcher);
  const [open, setOpen] = useState(false);
  const agentName = (id: string | null) => agents?.find((a) => a.id === id)?.name ?? "—";

  return (
    <>
      <PageHeader
        title="Campaigns"
        description="Outbound: an agent calls through your list. Inbound: an agent answers your number."
        action={
          <Button variant="primary" onClick={() => setOpen(true)}>
            <Plus className="h-4 w-4" /> New campaign
            <span className="rounded-full bg-white/25 px-1.5 py-px text-[10px] font-semibold uppercase">New: always-on</span>
          </Button>
        }
      />
      <Card>
        {error ? (
          <EmptyState icon={<Megaphone className="h-5 w-5" />} title="Couldn't load campaigns" description={error.message} />
        ) : !data ? (
          <div className="flex justify-center py-16">
            <Spinner />
          </div>
        ) : data.campaigns.length === 0 ? (
          <EmptyState
            icon={<Megaphone className="h-5 w-5" />}
            title="No campaigns yet"
            description="Create a campaign, import a CSV of contacts, pick an agent and hit start."
            action={
              <Button variant="primary" onClick={() => setOpen(true)}>
                <Plus className="h-4 w-4" /> New campaign
              </Button>
            }
          />
        ) : (
          <>
          {/* Phones: one card per campaign with status, progress and pause/resume. */}
          <ul className="divide-y divide-zinc-100 sm:hidden">
            {data.campaigns.map((c) => {
              const { done, pct } = progress(c);
              return (
                <li key={c.id} className="px-4 py-3.5">
                  <div className="flex items-start justify-between gap-3">
                    <Link href={`/campaigns/${c.id}`} className="min-w-0 font-medium text-zinc-900">
                      <span className="line-clamp-2">{c.name}</span>
                      <span className="mt-0.5 block text-xs font-normal text-zinc-500">{agentName(c.agent_id)}</span>
                    </Link>
                    <Badge tone={CAMPAIGN_TONE[c.status]}>{STATUS_LABEL[c.status] ?? c.status}</Badge>
                  </div>
                  {c.direction !== "inbound" && (
                    <div className="mt-2.5 flex items-center gap-2">
                      <div className="h-1.5 flex-1 rounded-full bg-zinc-100">
                        <div className="h-1.5 rounded-full bg-brand-500" style={{ width: `${pct}%` }} />
                      </div>
                      <span className="shrink-0 text-xs tabular-nums text-zinc-500">{done}/{c.total_targets} called</span>
                    </div>
                  )}
                  <div className="mt-2.5 flex items-center justify-between gap-3">
                    <span className="text-xs text-zinc-500">
                      <span className="font-semibold text-zinc-800">{c.total_booked}</span> booked · {c.total_qualified} qualified
                    </span>
                    {action(c)}
                  </div>
                </li>
              );
            })}
          </ul>
          <div className="hidden overflow-x-auto sm:block">
            <table className="w-full text-sm">
              <thead className="border-b border-zinc-100 text-left text-xs text-zinc-500">
                <tr>
                  <th className="px-5 py-3 font-medium">Campaign</th>
                  <th className="px-5 py-3 font-medium">Agent</th>
                  <th className="px-5 py-3 font-medium">Status</th>
                  <th className="px-5 py-3 font-medium">Progress</th>
                  <th className="px-5 py-3 text-right font-medium">Qualified</th>
                  <th className="px-5 py-3 text-right font-medium">Booked</th>
                  <th className="px-5 py-3 text-right font-medium">Created</th>
                  <th className="px-5 py-3"><span className="sr-only">Actions</span></th>
                </tr>
              </thead>
              <tbody className="divide-y divide-zinc-100">
                {data.campaigns.map((c) => {
                  const { pct } = progress(c);
                  return (
                    <tr key={c.id} className="hover:bg-zinc-50">
                      <td className="px-5 py-3">
                        <Link href={`/campaigns/${c.id}`} className="font-medium hover:text-brand-700">
                          {c.name}
                        </Link>
                        {c.always_on && (
                          <span className="ml-2 inline-flex items-center gap-1 rounded-full bg-violet-50 px-1.5 py-0.5 align-middle text-[10px] font-medium text-violet-700">
                            <InfinityIcon className="h-3 w-3" /> Always-on
                          </span>
                        )}
                        {c.direction === "inbound" && (
                          <span className="ml-2 inline-flex items-center gap-1 rounded-full bg-blue-50 px-1.5 py-0.5 align-middle text-[10px] font-medium text-blue-700">
                            <PhoneIncoming className="h-3 w-3" /> Inbound
                          </span>
                        )}
                        {c.call_window_start && c.call_days && (
                          <div className="mt-0.5 flex items-center gap-1 text-xs text-zinc-500">
                            <Clock className="h-3 w-3 shrink-0" />
                            <span className="truncate">
                              {describeWindow(c)}
                              {c.max_attempts > 1 ? ` · up to ${c.max_attempts} tries` : ""}
                            </span>
                          </div>
                        )}
                      </td>
                      <td className="px-5 py-3 text-zinc-600">{agentName(c.agent_id)}</td>
                      <td className="px-5 py-3">
                        <Badge tone={CAMPAIGN_TONE[c.status]}>{STATUS_LABEL[c.status] ?? c.status}</Badge>
                      </td>
                      <td className="px-5 py-3">
                        <div className="flex items-center gap-2">
                          <div className="h-1.5 w-24 rounded-full bg-zinc-100">
                            <div className="h-1.5 rounded-full bg-brand-500" style={{ width: `${pct}%` }} />
                          </div>
                          <span className="text-xs text-zinc-500">
                            {c.leads_dialed ?? c.total_dialed}/{c.total_targets}
                          </span>
                        </div>
                      </td>
                      <td className="px-5 py-3 text-right">{c.total_qualified}</td>
                      <td className="px-5 py-3 text-right">{c.total_booked}</td>
                      <td className="whitespace-nowrap px-5 py-3 text-right text-xs text-zinc-500">{timeAgo(c.created_at)}</td>
                      <td className="px-5 py-3 text-right">{action(c)}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
          </>
        )}
      </Card>
      <NewCampaignModal open={open} onClose={() => setOpen(false)} agents={agents ?? []} />
    </>
  );
}
