"use client";

import { IdCard, Sparkles } from "lucide-react";
import { useEffect, useState } from "react";
import useSWR from "swr";
import { useToast } from "@/components/toast";
import { Badge, Button, Card, Field, Input, Notice, Textarea } from "@/components/ui";
import { api, fetcher, post } from "@/lib/api";

const URL = "/api/business-profile/fact-card";

type CardData = Record<string, string | string[]>;
type Payload = { card: CardData; enabled: boolean; preview: string };

const TEXT: { key: string; label: string; hint: string; long?: boolean }[] = [
  { key: "company_name", label: "Company name", hint: "The name people hear on the call." },
  { key: "short_name", label: "Short name or abbreviation", hint: "If callers hear one, e.g. RCI." },
  { key: "short_name_said", label: "How to say it", hint: "e.g. R C I" },
  { key: "machine_name", label: "Name for phone menus and AI front desks", hint: "What to say when a machine asks who's calling." },
  { key: "what_we_do", label: "What you do", hint: "One plain sentence.", long: true },
  { key: "general_line", label: "Safe general answer", hint: "A true, general line for questions the card doesn't cover.", long: true },
  { key: "caller_name", label: "Who's calling", hint: "The agent's name, e.g. Jennifer." },
  { key: "caller_role", label: "Their role", hint: "e.g. with the acquisitions team" },
  { key: "service_area", label: "Area served", hint: "" },
  { key: "hours", label: "Hours", hint: "" },
  { key: "number_source", label: "How you found the contact", hint: "Only what you're happy for the agent to say.", long: true },
];
const LISTS: { key: string; label: string; hint: string }[] = [
  { key: "allowed_claims", label: "Things the agent may say", hint: "One per line, e.g. We close in as little as 7 days." },
  { key: "forbidden_claims", label: "Things the agent must never say", hint: "One per line, e.g. We're licensed agents." },
];

export function FactCard() {
  const { data, mutate } = useSWR<Payload>(URL, fetcher);
  const toast = useToast();
  const [card, setCard] = useState<CardData>({});
  const [busy, setBusy] = useState<"save" | "draft" | null>(null);

  useEffect(() => {
    if (data) setCard(data.card || {});
  }, [data]);

  if (!data) return null;
  const review = new Set((card.needs_review as string[] | undefined) ?? []);
  const set = (key: string, value: string | string[]) => {
    const next = { ...card, [key]: value };
    next.needs_review = [...review].filter((k) => k !== key);
    setCard(next);
  };
  const text = (key: string) => (typeof card[key] === "string" ? (card[key] as string) : "");
  const list = (key: string) => (Array.isArray(card[key]) ? (card[key] as string[]).join("\n") : "");

  return (
    <Card className="p-4 sm:p-5">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
        <div className="flex gap-3">
          <div className="flex h-10 w-10 shrink-0 items-center justify-center rounded-xl bg-brand-50 text-brand-600">
            <IdCard className="h-5 w-5" />
          </div>
          <div>
            <div className="flex flex-wrap items-center gap-2">
              <h2 className="text-base font-semibold text-zinc-900">Fact card</h2>
              <Badge tone={data.enabled ? "green" : "gray"}>{data.enabled ? "Used on calls" : "Not used on calls yet"}</Badge>
            </div>
            <p className="mt-0.5 text-sm text-zinc-500">
              Short facts your agents use to say who they're calling for: what your abbreviation means, who's calling, and a safe answer when
              they don't know. They never make up anything that isn't here.
            </p>
          </div>
        </div>
        <Button
          variant="secondary"
          loading={busy === "draft"}
          onClick={async () => {
            setBusy("draft");
            try {
              const out = await post<{ card: CardData }>(`${URL}/draft`);
              setCard(out.card);
              toast("Draft filled in from your business profile. Check each field, then save.");
            } catch (e) {
              toast(e instanceof Error ? e.message : "Couldn't draft the card", "error");
            } finally {
              setBusy(null);
            }
          }}
        >
          {busy !== "draft" && <Sparkles className="h-4 w-4" />}
          Draft from my profile
        </Button>
      </div>

      {!data.enabled && (
        <div className="mt-4"><Notice tone="blue">
          You can fill this in now. The BlackSync team turns it on for your calls after a test call.
        </Notice></div>
      )}

      <div className="mt-4 grid gap-3 sm:grid-cols-2">
        {TEXT.map((f) => (
          <div key={f.key} className={f.long ? "sm:col-span-2" : ""}>
            <Field label={f.label} hint={review.has(f.key) ? <span className="font-medium text-amber-700">Filled in automatically: check this. {f.hint}</span> : f.hint}>
              {f.long ? (
                <Textarea rows={2} value={text(f.key)} onChange={(e) => set(f.key, e.target.value)} />
              ) : (
                <Input value={text(f.key)} onChange={(e) => set(f.key, e.target.value)} />
              )}
            </Field>
          </div>
        ))}
        {LISTS.map((f) => (
          <div key={f.key} className="sm:col-span-2">
            <Field label={f.label} hint={review.has(f.key) ? <span className="font-medium text-amber-700">Filled in automatically: check this. {f.hint}</span> : f.hint}>
              <Textarea
                rows={3}
                value={list(f.key)}
                onChange={(e) => set(f.key, e.target.value.split("\n"))}
              />
            </Field>
          </div>
        ))}
      </div>

      <div className="mt-4 flex justify-end">
        <Button
          loading={busy === "save"}
          onClick={async () => {
            setBusy("save");
            try {
              const clean: CardData = { ...card };
              for (const f of LISTS) if (Array.isArray(clean[f.key])) clean[f.key] = (clean[f.key] as string[]).filter((x) => x.trim());
              const out = await api<Payload>(URL, { method: "PUT", body: JSON.stringify({ card: clean }) });
              await mutate(out, false);
              toast("Fact card saved");
            } catch (e) {
              toast(e instanceof Error ? e.message : "Couldn't save the card", "error");
            } finally {
              setBusy(null);
            }
          }}
        >
          Save fact card
        </Button>
      </div>
    </Card>
  );
}
