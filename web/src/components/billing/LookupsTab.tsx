"use client";

import { Gift, Wallet } from "lucide-react";
import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { useEffect, useRef, useState } from "react";
import useSWR, { mutate } from "swr";
import { useToast } from "@/components/toast";
import { Button, Input, Notice, Spinner } from "@/components/ui";
import { Card, CardHeader, emptyCls, listCls, rowCls } from "./surface";
import { fetcher, post } from "@/lib/api";
import { type CheckoutResult, startCheckout } from "@/lib/helcim";
import { CountryPopup } from "./CountryPopup";
import { useInAppPay } from "./InAppPay";
import { cn } from "@/lib/utils";
import { type Catalog, type LookupStatus, fmtDateTime, usd } from "./types";

interface LookupsData extends LookupStatus {
  ledger: { id: string; amount_cents: number; balance_after_cents: number; kind: string; note: string; created_at: string | null; contact_id?: string | null }[];
}

export function LookupsTab({ canManage }: { canManage: boolean }) {
  const toast = useToast();
  const { data } = useSWR<LookupsData>("/api/billing/lookups", fetcher);
  const { data: cat } = useSWR<Catalog>("/api/billing/catalog", fetcher);
  const [busy, setBusy] = useState<string | null>(null);
  const { data: countryData } = useSWR<{ country: string }>("/api/billing/country", fetcher);
  const [askCountry, setAskCountry] = useState<string | null>(null);
  const inApp = useInAppPay(() => { mutate("/api/billing/lookups"); }, (r) => void add(r.key, "US", true));
  const [custom, setCustom] = useState("");
  const params = useSearchParams();
  const asked = useRef(false);
  const customRef = useRef<HTMLInputElement>(null);
  // Sparky's low-balance card links here with ?topup=<cents> or ?topup=custom.
  useEffect(() => {
    const want = params.get("topup");
    if (!want || asked.current || !cat || !countryData) return;
    asked.current = true;
    if (want === "custom") customRef.current?.focus();
    else if (/^\d+$/.test(want)) void add(`wallet_${want}`);
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [params, cat, countryData]);

  if (!data || !cat)
    return (
      <div className="flex justify-center py-16">
        <Spinner />
      </div>
    );

  async function add(key: string, countryOverride?: string, hosted = false) {
    const cents = Number(key.replace("wallet_", ""));
    if (!hosted && cents > 0 && countryData?.country === "US" && inApp.start({
      kind: "lookup_funds", key, amountCents: cents, label: `${usd(cents)} wallet top-up`,
    })) return;
    if (!countryOverride) {
      setAskCountry(key);
      return;
    }
    setBusy(key);
    try {
      const res = await startCheckout(await post<CheckoutResult>("/api/billing/lookups/checkout", { amount: key }));
      if (res === "redirect") return;
      if (res) {
        toast("Payment received. Funds added.", "success");
        mutate("/api/billing/lookups");
      }
      setBusy(null);
    } catch (e) {
      toast((e as Error).message, "error");
      setBusy(null);
    }
  }

  const price = data.price_cents;
  const range = cat.wallet_custom ?? { min_cents: 500, max_cents: 100000 };
  const available = cat.lookup_funds.some((f) => f.available);
  function addCustom() {
    const cents = Math.round(Number(custom) * 100);
    if (!(cents >= range.min_cents && cents <= range.max_cents))
      return toast(`Enter between ${usd(range.min_cents, 0)} and ${usd(range.max_cents, 0)}.`, "error");
    void add(`wallet_${cents}`);
  }
  return (
    <div className="flex flex-col gap-6">
      {inApp.modal}
      <div className="grid gap-4 md:grid-cols-3">
        <Card className="rounded-2xl p-6 md:col-span-2">
          <div className="flex items-center gap-2 text-xs font-medium text-zinc-500">
            <Wallet className="h-4 w-4" /> Wallet
          </div>
          <div className="mt-2 font-display text-3xl font-semibold tabular-nums">{data.unlimited ? "Unlimited" : usd(data.balance_cents)}</div>
          <p className="mt-1 text-sm text-zinc-600">
            Find B2B: from $0.17 per contact found with a verified email or phone. Nothing is charged when no one is found.
            {price != null && ` Property owners: ${usd(price)} per lookup, ${data.policy === "match" ? "only when an owner is found" : "per completed lookup"}.`}
          </p>
          <p className="mt-2 text-xs text-zinc-500">Dollars, not credits: the balance never expires. It pays for lead data only and is separate from calling credits.</p>
          {data.prepaid_credits > 0 && <p className="mt-2 text-xs text-zinc-600">You also have {data.prepaid_credits.toLocaleString()} prepaid lookups — they&apos;re used before your balance.</p>}
        </Card>
        <Card className="rounded-2xl p-6">
          <div className="flex items-center gap-2 text-xs font-medium text-zinc-500">
            <Gift className="h-4 w-4" /> Free lookups today
          </div>
          <div className="mt-2 font-display text-3xl font-semibold tabular-nums">
            {data.free_remaining}
            <span className="text-lg text-zinc-400"> / {data.free_daily}</span>
          </div>
          <p className="mt-1 text-xs text-zinc-500">Single-address lookups. Resets at midnight UTC. Re-opening a saved result is always free.</p>
          <Link href="/lead-finder" className="mt-3 inline-block text-sm font-medium text-brand-700 hover:text-brand-800">
            Open Lead Finder →
          </Link>
        </Card>
      </div>

      <Card className="rounded-2xl p-6">
        <div className="text-sm font-semibold text-zinc-900">Add funds</div>
        <div className="mt-3 flex flex-wrap items-end gap-2">
          {cat.lookup_funds.map((f) => (
            <Button key={f.key} loading={busy === f.key} disabled={!canManage || !f.available || !!busy} onClick={() => void add(f.key)}>
              Add {usd(f.amount_cents, 0)}
            </Button>
          ))}
          <div className="flex items-end gap-2">
            <div className="relative">
              <span className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-sm text-zinc-400">$</span>
              <Input ref={customRef} inputMode="decimal" value={custom} onChange={(e) => setCustom(e.target.value.replace(/[^0-9.]/g, ""))}
                     onKeyDown={(e) => e.key === "Enter" && addCustom()} placeholder="Other" className="w-28 pl-6" aria-label="Custom amount in dollars" />
            </div>
            <Button variant="secondary" disabled={!canManage || !available || !!busy || !custom} onClick={addCustom}>Add</Button>
          </div>
        </div>
        <p className="mt-2 text-xs text-zinc-500">{usd(range.min_cents, 0)}–{usd(range.max_cents, 0)}. Added the moment the payment clears.</p>
        {!available && <div className="mt-3"><Notice>Adding funds online isn&apos;t available yet. Contact us to top up.</Notice></div>}
      </Card>

      <Card>
        <CardHeader title="Transactions" />
        {data.ledger.length === 0 ? (
          <p className={emptyCls}>No activity yet.</p>
        ) : (
          <ul className={listCls}>
            {data.ledger.map((t) => (
              <li key={t.id} className={cn("flex items-center justify-between gap-3", rowCls)}>
                <span className="min-w-0">
                  {t.contact_id ? (
                    <Link href={`/contacts/${t.contact_id}`} className="block truncate text-zinc-800 hover:text-brand-700">{t.note || t.kind}</Link>
                  ) : (
                    <span className="block truncate text-zinc-800">{t.note || t.kind}</span>
                  )}
                  <span className="text-xs text-zinc-400">{fmtDateTime(t.created_at)}</span>
                </span>
                <span className="shrink-0 text-right">
                  <span className={cn("block font-mono tabular-nums", t.amount_cents > 0 ? "text-emerald-700" : "text-zinc-700")}>
                    {t.amount_cents > 0 ? "+" : ""}
                    {usd(t.amount_cents)}
                  </span>
                  <span className="text-xs tabular-nums text-zinc-400">{usd(t.balance_after_cents)}</span>
                </span>
              </li>
            ))}
          </ul>
        )}
      </Card>
    <CountryPopup
      initial={countryData?.country}
      open={askCountry !== null}
      onDone={(country) => { const key = askCountry; setAskCountry(null); if (key) void add(key, country); }}
      onCancel={() => setAskCountry(null)}
    />
    </div>
  );
}
