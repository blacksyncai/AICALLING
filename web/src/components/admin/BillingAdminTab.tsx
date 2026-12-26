"use client";

import { CheckCircle2, CircleAlert, RefreshCw } from "lucide-react";
import Link from "next/link";
import { useEffect, useState } from "react";
import useSWR, { useSWRConfig } from "swr";
import { usd, fmtDateTime } from "@/components/billing/types";
import { Badge, Button, Card, CardHeader, Field, Input, Notice, Select, Spinner } from "@/components/ui";
import { useToast } from "@/components/toast";
import { api, fetcher, patch, post } from "@/lib/api";

interface BillingSettings {
  property_lookup_price_cents: number | null;
  lookup_charge_policy: "match" | "completed";
  lookup_free_daily: number;
  model_credit_rates: Record<string, number>;
  premium_voice_surcharge: number;
  included_phone_numbers: number;
  phone_minute_fee: number;
  free_test_minutes: number;
  min_ai_billable_seconds?: number;
  auto_recharge_max_monthly_cents: number;
  no_plan_entitlements?: string;
  radar_plans?: string[];
  sales_booking_url?: string;
  onboarding_booking_url?: string;
  expert_booking_url?: string;
  prospect_price_tiers?: number[][];
  prospect_over_tier_markup_cents?: number;
  prospect_profile_cents?: number;
  prospect_email_cents?: number;
  prospect_phone_cents?: number;
  prospect_free_contacts?: number;
  prospect_deep_max_cents?: number;
  prospect_deep_markup_cents?: number;
  prospect_max_per_run?: number;
  prospect_monthly_cap_cents?: number;
  stripe_ready: boolean;
  webhook_ready: boolean;
  included_credits_rollover: boolean;
}

interface CatalogItem {
  kind: string;
  key: string;
  name: string;
  amount_cents: number;
  lookup_key: string;
  type: string;
  price_id: string | null;
  status: "ok" | "missing" | "mismatch" | "unconfigured";
  detail: string;
}

interface Failures {
  webhook_failures: { id: string; type: string; error: string | null; at: string | null }[];
  payment_failures: { id: string; org_id: string; org_name: string; kind: string; amount_cents: number; error: string | null; at: string | null }[];
  auto_recharge_errors: { org_id: string; org_name: string; error: string | null; failures: number; enabled: boolean }[];
}

const STATUS_TONE = { ok: "green", missing: "red", mismatch: "amber", unconfigured: "gray" } as const;

/** Admin portal → Billing: pricing & policies, the Stripe catalog check, and payment/webhook failures. */
export function BillingAdminTab() {
  return (
    <div className="flex min-w-0 flex-col gap-6">
      <StripeConnectCard />
      <ProspectorCard />
      <div className="grid min-w-0 gap-6 lg:grid-cols-2">
        <div className="flex min-w-0 flex-col gap-6">
          <PricingCard />
        </div>
        <div className="flex min-w-0 flex-col gap-6">
          <CatalogCard />
          <FailuresCard />
        </div>
      </div>
    </div>
  );
}

interface StripeConnection {
  publishable_hint?: string;
  in_app_ready?: boolean;
  connected: boolean;
  source: "environment" | "portal" | null;
  mode: "live" | "test" | null;
  key_hint: string;
  account_name: string | null;
  webhook_ready: boolean;
  webhook_url: string;
  can_store: boolean;
  warning?: string | null;
}

function StripeConnectCard() {
  const toast = useToast();
  const { data, mutate } = useSWR<StripeConnection>("/api/admin/billing/stripe", fetcher);
  const { mutate: refreshAll } = useSWRConfig();
  const [key, setKey] = useState("");
  const [editing, setEditing] = useState(false);
  const [busy, setBusy] = useState(false);

  if (!data) return null;

  async function connect(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    try {
      const r = await post<StripeConnection>("/api/admin/billing/stripe", { secret_key: key.trim() });
      setKey("");
      setEditing(false);
      await mutate(r, { revalidate: false });
      void refreshAll((k) => typeof k === "string" && k.startsWith("/api/admin/billing"));
      toast(r.warning ?? `Stripe connected${r.account_name ? ` — ${r.account_name}` : ""}`, r.warning ? "error" : undefined);
    } catch (err) {
      toast((err as Error).message, "error");
    } finally {
      setBusy(false);
    }
  }

  async function disconnect() {
    if (!window.confirm("Disconnect Stripe? Purchases stop working until a key is connected again.")) return;
    setBusy(true);
    try {
      await mutate(await api<StripeConnection>("/api/admin/billing/stripe", { method: "DELETE" }), { revalidate: false });
      void refreshAll((k) => typeof k === "string" && k.startsWith("/api/admin/billing"));
      toast("Stripe disconnected");
    } catch (err) {
      toast((err as Error).message, "error");
    } finally {
      setBusy(false);
    }
  }

  const showForm = !data.connected || editing;
  return (
    <Card className="overflow-hidden">
      <div className="flex flex-wrap items-center gap-4 p-5">
        <span className="flex h-11 w-11 shrink-0 items-center justify-center rounded-xl bg-[#635bff] text-lg font-bold text-white shadow-[0_6px_16px_-6px_rgba(99,91,255,0.8)]">S</span>
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-2">
            <h3 className="font-semibold text-zinc-900">Stripe</h3>
            {data.connected ? (
              <>
                <Badge tone="green">Connected</Badge>
                <Badge tone={data.mode === "live" ? "violet" : "amber"}>{data.mode === "live" ? "Live mode" : "Test mode"}</Badge>
              </>
            ) : (
              <Badge tone="gray">Not connected</Badge>
            )}
          </div>
          <p className="mt-0.5 text-xs text-zinc-500">
            {data.connected
              ? `${data.account_name ? `${data.account_name} · ` : ""}key ${data.key_hint} · ${data.webhook_ready ? "webhook active" : "webhook not set up"}`
              : "Paste your secret key to turn on payments. It's checked with Stripe, stored encrypted and never shown again."}
          </p>
        </div>
        {data.connected && data.source === "portal" && !editing && (
          <div className="flex gap-2">
            <Button size="sm" onClick={() => setEditing(true)}>Replace key</Button>
            <Button size="sm" variant="ghost" onClick={() => void disconnect()} loading={busy}>Disconnect</Button>
          </div>
        )}
      </div>
      {data.connected && data.source === "environment" && (
        <div className="border-t border-zinc-100 px-5 py-3 text-xs text-zinc-500">Set by the STRIPE_SECRET_KEY environment variable on the server.</div>
      )}
      {showForm && data.source !== "environment" && (
        <form onSubmit={connect} className="flex flex-col gap-3 border-t border-zinc-100 bg-zinc-50/60 p-5">
          {!data.can_store ? (
            <Notice>Secure storage isn&apos;t set up on the server yet (SECRETS_ENCRYPTION_KEY).</Notice>
          ) : (
            <>
              <div className="flex flex-col gap-2 sm:flex-row">
                <Input
                  type="password"
                  autoComplete="off"
                  spellCheck={false}
                  value={key}
                  onChange={(e) => setKey(e.target.value)}
                  placeholder="sk_live_…"
                  className="font-mono"
                  aria-label="Stripe secret key"
                />
                <div className="flex gap-2">
                  <Button variant="primary" className="shrink-0 whitespace-nowrap" loading={busy} disabled={key.trim().length < 20}>
                    Connect Stripe
                  </Button>
                  {editing && <Button type="button" variant="ghost" onClick={() => { setEditing(false); setKey(""); }}>Cancel</Button>}
                </div>
              </div>
              <p className="text-xs text-zinc-500">
                Stripe Dashboard → Developers → API keys → Secret key. We also create the webhook at <span className="font-mono">{data.webhook_url}</span> automatically.
              </p>
            </>
          )}
        </form>
      )}
      {data.connected && <InAppKeyRow data={data} onSaved={(r) => void mutate(r, { revalidate: false })} />}
    </Card>
  );
}

/** The publishable key turns on paying by card inside the app (Credits, Lead lookups, Invoices → Saved cards). */
function InAppKeyRow({ data, onSaved }: { data: StripeConnection; onSaved: (r: StripeConnection) => void }) {
  const toast = useToast();
  const [pk, setPk] = useState("");
  const [busy, setBusy] = useState(false);
  const want = data.mode === "test" ? "pk_test_…" : "pk_live_…";

  async function save(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    try {
      const r = await post<StripeConnection>("/api/admin/billing/stripe/publishable", { publishable_key: pk.trim() });
      setPk("");
      onSaved(r);
      toast(r.in_app_ready ? "In-app payments are on" : "Key saved");
    } catch (err) {
      toast((err as Error).message, "error");
    } finally {
      setBusy(false);
    }
  }

  return (
    <form onSubmit={save} className="flex flex-col gap-2 border-t border-zinc-100 p-5">
      <div className="flex flex-wrap items-center gap-2 text-sm font-medium text-zinc-900">
        Pay inside the app
        {data.in_app_ready ? <Badge tone="green">On</Badge> : <Badge tone="gray">Off</Badge>}
      </div>
      <p className="text-xs text-zinc-500">
        {data.in_app_ready
          ? `Clients pay for credits and lead lookups with a saved card without leaving BlackSync (key ${data.publishable_hint}). Plans still use Stripe Checkout.`
          : "Paste the publishable key (Stripe Dashboard → Developers → API keys) so US clients can save a card and pay without leaving the app."}
      </p>
      {data.can_store && (
        <div className="flex flex-col gap-2 sm:flex-row">
          <Input value={pk} onChange={(e) => setPk(e.target.value)} placeholder={want} className="font-mono"
                 autoComplete="off" spellCheck={false} aria-label="Stripe publishable key" />
          <Button variant="primary" className="shrink-0 whitespace-nowrap" loading={busy} disabled={!pk.trim().startsWith("pk_")}>
            {data.in_app_ready ? "Replace key" : "Turn on"}
          </Button>
        </div>
      )}
    </form>
  );
}

interface TregConnection { connected: boolean; source: "environment" | "portal" | null; key_hint: string; can_store: boolean; balance_usd?: number }

const PROSPECT_FIELDS: [keyof BillingSettings, string, string, boolean][] = [
  ["prospect_over_tier_markup_cents", "Above the top tier: our cost + ($)", "When the waterfall costs more than the last tier, so a contact never loses money.", true],
  ["prospect_deep_max_cents", "Deep search: most we pay per number ($)", "For numbers the standard lookup missed. The standard lookup stops at $0.06.", true],
  ["prospect_free_contacts", "Free contacts per account", "Once, to try it.", false],
  ["prospect_max_per_run", "Most people per run", "", false],
  ["prospect_monthly_cap_cents", "Monthly limit per account ($)", "0 = no limit.", true],
];

const onlyMoney = (v: string) => v.replace(/[^0-9.]/g, "");
const onlyDigits = (v: string) => v.replace(/[^0-9]/g, "");

/** Prospector (B2B people search): the Treg data key and the prices customers pay per person. */
function ProspectorCard() {
  const toast = useToast();
  const { data, mutate } = useSWR<TregConnection>("/api/admin/billing/treg", fetcher);
  const { data: cfg, mutate: mutateCfg } = useSWR<BillingSettings>("/api/admin/billing/settings", fetcher);
  const [key, setKey] = useState("");
  const [busy, setBusy] = useState(false);
  const [form, setForm] = useState<Record<string, string> | null>(null);
  const [tiers, setTiers] = useState<string[][] | null>(null);

  useEffect(() => {
    if (cfg && !form) {
      setForm(Object.fromEntries(PROSPECT_FIELDS.map(([k, , , money]) => {
        const v = Number(cfg[k] ?? 0);
        return [k, money ? (v / 100).toFixed(2) : String(v)];
      })));
      setTiers((cfg.prospect_price_tiers ?? [[6, 17], [12, 20], [18, 22], [25, 25]]).map(([c, p]) => [(c / 100).toFixed(2), (p / 100).toFixed(2)]));
    }
  }, [cfg, form]);

  if (!data) return null;

  async function connect(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    try {
      const r = await post<TregConnection>("/api/admin/billing/treg", { api_key: key.trim() });
      setKey("");
      await mutate(r, { revalidate: false });
      toast(`Prospector data key saved${r.balance_usd != null ? ` — Treg balance $${r.balance_usd.toFixed(2)}` : ""}`);
    } catch (err) {
      toast((err as Error).message, "error");
    } finally {
      setBusy(false);
    }
  }

  async function savePrices() {
    if (!form) return;
    setBusy(true);
    try {
      await patch("/api/admin/billing/settings", {
        ...Object.fromEntries(PROSPECT_FIELDS.map(([k, , , money]) => [k, money ? Math.round(Number(form[k] || 0) * 100) : Number(form[k] || 0)])),
        prospect_price_tiers: (tiers ?? []).filter(([c, p]) => c && p).map(([c, p]) => [Math.round(Number(c) * 100), Math.round(Number(p) * 100)]),
        reason: "Find B2B pricing from admin portal",
      });
      await mutateCfg();
      setForm(null);
      toast("Prospector prices saved");
    } catch (err) {
      toast((err as Error).message, "error");
    } finally {
      setBusy(false);
    }
  }

  return (
    <Card className="overflow-hidden">
      <div className="flex flex-wrap items-center gap-4 p-5">
        <span className="flex h-11 w-11 shrink-0 items-center justify-center rounded-xl bg-zinc-900 text-lg font-bold text-white">P</span>
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-2">
            <h3 className="font-semibold text-zinc-900">Prospector (Treg)</h3>
            {data.connected ? <Badge tone="green">Connected</Badge> : <Badge tone="gray">Not connected</Badge>}
          </div>
          <p className="mt-0.5 text-xs text-zinc-500">
            {data.connected
              ? `B2B people search, email and phone for Sparky's lead agents · key ${data.key_hint}${data.source === "environment" ? " (TREG_API_KEY)" : ""}`
              : "Paste the Treg key to turn on B2B lead search in Sparky. It's checked with Treg and stored encrypted."}
          </p>
        </div>
      </div>
      {data.source !== "environment" && (
        <form onSubmit={connect} className="flex flex-col gap-2 border-t border-zinc-100 bg-zinc-50/60 p-5 sm:flex-row">
          <Input type="password" autoComplete="off" spellCheck={false} value={key} onChange={(e) => setKey(e.target.value)}
            placeholder={data.connected ? "Replace key: treg_…" : "treg_…"} className="font-mono" aria-label="Treg API key" />
          <Button variant="primary" className="shrink-0 whitespace-nowrap" loading={busy} disabled={key.trim().length < 10 || !data.can_store}>
            {data.connected ? "Replace key" : "Connect"}
          </Button>
        </form>
      )}
      {form && tiers && (
        <div className="border-t border-zinc-100 p-5">
          <div className="mb-1 text-sm font-semibold text-zinc-900">Price per found contact</div>
          <p className="mb-3 text-xs text-zinc-500">Our waterfall cost for the person → what the client pays. Charged only when a verified email or phone comes back. Changes apply to the next run, no deploy.</p>
          <div className="mb-5 space-y-2">
            {tiers.map(([c, p], i) => (
              <div key={i} className="flex items-center gap-2 text-sm text-zinc-600">
                <span className="w-24 shrink-0">Cost up to $</span>
                <Input inputMode="decimal" className="w-24" value={c} aria-label={`Tier ${i + 1} max cost`}
                  onChange={(e) => setTiers(tiers.map((t, j) => (j === i ? [onlyMoney(e.target.value), t[1]] : t)))} />
                <span className="shrink-0">→ charge $</span>
                <Input inputMode="decimal" className="w-24" value={p} aria-label={`Tier ${i + 1} price`}
                  onChange={(e) => setTiers(tiers.map((t, j) => (j === i ? [t[0], onlyMoney(e.target.value)] : t)))} />
                <Button variant="ghost" onClick={() => setTiers(tiers.filter((_, j) => j !== i))} disabled={tiers.length <= 1}>Remove</Button>
              </div>
            ))}
            <Button variant="secondary" onClick={() => setTiers([...tiers, ["", ""]])} disabled={tiers.length >= 12}>Add tier</Button>
          </div>
          <div className="grid gap-4 sm:grid-cols-3">
            {PROSPECT_FIELDS.map(([k, label, hint, money]) => (
              <Field key={k} label={label} hint={hint || undefined}>
                <Input inputMode={money ? "decimal" : "numeric"} value={form[k]}
                  onChange={(e) => setForm({ ...form, [k]: money ? onlyMoney(e.target.value) : onlyDigits(e.target.value) })} />
              </Field>
            ))}
          </div>
          <div className="mt-4 flex justify-end">
            <Button variant="primary" loading={busy} onClick={() => void savePrices()}>Save Find B2B pricing</Button>
          </div>
        </div>
      )}
    </Card>
  );
}

function PricingCard() {
  const toast = useToast();
  const { data, mutate } = useSWR<BillingSettings>("/api/admin/billing/settings", fetcher);
  const [form, setForm] = useState<Record<string, string> | null>(null);
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    if (data && !form)
      setForm({
        price: data.property_lookup_price_cents == null ? "" : (data.property_lookup_price_cents / 100).toFixed(2),
        policy: data.lookup_charge_policy,
        free: String(data.lookup_free_daily),
        surcharge: String(data.premium_voice_surcharge),
        noPlan: data.no_plan_entitlements ?? "teams",
        radar: (data.radar_plans ?? ["growth", "teams", "managed"]).join(","),
        sales: data.sales_booking_url ?? "",
        onboarding: data.onboarding_booking_url ?? "",
        expert: data.expert_booking_url ?? "",
        phoneFee: String(data.phone_minute_fee ?? 0.053),
        freeTest: String(data.free_test_minutes ?? 10),
        minAi: String(data.min_ai_billable_seconds ?? 10),
        cap: String(Math.round(data.auto_recharge_max_monthly_cents / 100)),
        ...Object.fromEntries(Object.entries(data.model_credit_rates).map(([k, v]) => [`rate:${k}`, String(v)])),
      });
  }, [data, form]);

  if (!data || !form)
    return (
      <Card className="flex justify-center py-10">
        <Spinner />
      </Card>
    );

  const set = (k: string, v: string) => setForm({ ...form, [k]: v });

  async function save() {
    if (!form || !data) return;
    const price = form.price.trim();
    if (price && !(Number(price) > 0)) return toast("Enter a lookup price above $0, or leave it empty to keep paid lookups off.", "error");
    if (price && Number(price) * 100 !== (data.property_lookup_price_cents ?? 0) &&
        !window.confirm(`Set paid lookups to $${Number(price).toFixed(2)} each? Customers see this price and confirm it before every paid lookup.`)) return;
    setSaving(true);
    try {
      const rates = Object.fromEntries(Object.entries(form).filter(([k]) => k.startsWith("rate:")).map(([k, v]) => [k.slice(5), Number(v)]));
      await patch("/api/admin/billing/settings", {
        ...(price ? { property_lookup_price_cents: Math.round(Number(price) * 100) } : { clear_lookup_price: true }),
        lookup_charge_policy: form.policy,
        lookup_free_daily: Number(form.free),
        premium_voice_surcharge: Number(form.surcharge),
        no_plan_entitlements: form.noPlan,
        radar_plans: form.radar.split(",").filter(Boolean),
        ...(form.sales.trim() ? { sales_booking_url: form.sales.trim() } : {}),
        ...(form.onboarding.trim() ? { onboarding_booking_url: form.onboarding.trim() } : {}),
        ...(form.expert.trim() ? { expert_booking_url: form.expert.trim() } : {}),
        phone_minute_fee: Number(form.phoneFee),
        free_test_minutes: Number(form.freeTest),
        min_ai_billable_seconds: Number(form.minAi),
        auto_recharge_max_monthly_cents: Math.round(Number(form.cap) * 100),
        model_credit_rates: rates,
        reason: "Updated from admin portal",
      });
      await mutate();
      setForm(null);
      toast("Billing settings saved");
    } catch (e) {
      toast((e as Error).message, "error");
    } finally {
      setSaving(false);
    }
  }

  return (
    <Card>
      <CardHeader title="Pricing & policies" description="Every change is saved to the audit log" />
      <div className="flex flex-col gap-5 p-5">
        <div className="grid gap-4 sm:grid-cols-2">
          <Field label="Paid lookup price ($)" hint={data.property_lookup_price_cents == null ? "Empty = paid lookups off" : "Leave empty to turn paid lookups off"}>
            <Input inputMode="decimal" value={form.price} onChange={(e) => set("price", e.target.value.replace(/[^\d.]/g, ""))} placeholder="Not set" />
          </Field>
          <Field label="Charge lookups">
            <Select value={form.policy} onChange={(e) => set("policy", e.target.value)}>
              <option value="match">Only when an owner is found</option>
              <option value="completed">Every completed lookup</option>
            </Select>
          </Field>
          <Field label="Free single lookups / day">
            <Input inputMode="numeric" value={form.free} onChange={(e) => set("free", e.target.value.replace(/\D/g, ""))} />
          </Field>
          <Field label="Accounts without a plan get" hint="Free trials and lapsed plans. Teams keeps today's access; Solo is stricter.">
            <Select value={form.noPlan} onChange={(e) => set("noPlan", e.target.value)}>
              {["solo", "growth", "teams", "managed"].map((p) => (
                <option key={p} value={p}>{p[0].toUpperCase() + p.slice(1)} limits</option>
              ))}
            </Select>
          </Field>
          <Field label="Plans with Radar" hint="Paid or admin-assigned. Others see the Radar demo.">
            <div className="flex flex-wrap gap-1.5">
              {["solo", "growth", "teams", "managed"].map((p) => {
                const on = form.radar.split(",").includes(p);
                return (
                  <button key={p} type="button"
                    onClick={() => set("radar", (on ? form.radar.split(",").filter((x) => x !== p) : [...form.radar.split(",").filter(Boolean), p]).join(","))}
                    className={`rounded-full px-3 py-1 text-xs font-medium ring-1 ${on ? "bg-zinc-900 text-white ring-zinc-900" : "bg-white text-zinc-600 ring-zinc-200"}`}>
                    {p[0].toUpperCase() + p.slice(1)}
                  </button>
                );
              })}
            </div>
          </Field>
          <Field label="Sales booking link (Managed → Contact Sales)">
            <Input value={form.sales} onChange={(e) => set("sales", e.target.value)} placeholder="https://cal.com/…" />
          </Field>
          <Field label="Managed onboarding booking link">
            <Input value={form.onboarding} onChange={(e) => set("onboarding", e.target.value)} placeholder="https://cal.com/…" />
          </Field>
          <Field label="Developer build booking link" hint="Cal.com links open embedded on the expert page.">
            <Input value={form.expert} onChange={(e) => set("expert", e.target.value)} placeholder="https://cal.com/…" />
          </Field>
          <Field label="Premium voice surcharge (credits/min)">
            <Input inputMode="decimal" value={form.surcharge} onChange={(e) => set("surcharge", e.target.value.replace(/[^\d.]/g, ""))} />
          </Field>
          <Field label="Phone line fee (credits per started minute)" hint="Added to every connected phone call, like the carrier bills.">
            <Input inputMode="decimal" value={form.phoneFee} onChange={(e) => set("phoneFee", e.target.value.replace(/[^\d.]/g, ""))} />
          </Field>
          <Field label="Free browser-test minutes per account" hint="After these, tests use credits at the model rate.">
            <Input inputMode="numeric" value={form.freeTest} onChange={(e) => set("freeTest", e.target.value.replace(/\D/g, ""))} />
          </Field>
          <Field label="No AI charge under (seconds)" hint="Phone calls shorter than this, and voicemails, pay only the phone line fee.">
            <Input inputMode="numeric" value={form.minAi} onChange={(e) => set("minAi", e.target.value.replace(/\D/g, ""))} />
          </Field>
          <Field label="Auto-recharge monthly cap ($)">
            <Input inputMode="numeric" value={form.cap} onChange={(e) => set("cap", e.target.value.replace(/\D/g, ""))} />
          </Field>
        </div>
        <div>
          <div className="mb-2 text-xs font-medium text-zinc-700">Credits per connected minute, by model</div>
          <div className="grid gap-2 sm:grid-cols-2">
            {Object.keys(data.model_credit_rates).map((m) => (
              <label key={m} className="flex items-center justify-between gap-2 rounded-lg border border-zinc-200 px-3 py-1.5 text-sm">
                <span className="whitespace-nowrap font-mono text-xs text-zinc-600">{m}</span>
                <span className="w-16 shrink-0">
                  <Input className="h-8 text-right" inputMode="decimal" value={form[`rate:${m}`]} onChange={(e) => set(`rate:${m}`, e.target.value.replace(/[^\d.]/g, ""))} aria-label={`${m} credits per minute`} />
                </span>
              </label>
            ))}
          </div>
        </div>
        <p className="text-xs text-zinc-500">
          Included credits {data.included_credits_rollover ? "roll over" : "expire at the end of each billing cycle"} (INCLUDED_CREDITS_ROLLOVER).
        </p>
        <div className="flex justify-end">
          <Button variant="primary" loading={saving} onClick={() => void save()}>
            Save settings
          </Button>
        </div>
      </div>
    </Card>
  );
}

function CatalogCard() {
  const toast = useToast();
  const { data, mutate, isValidating } = useSWR<{ stripe_ready: boolean; items: CatalogItem[] }>("/api/admin/billing/catalog", fetcher);
  const [creating, setCreating] = useState<string | null>(null);
  const { data: settings } = useSWR<BillingSettings>("/api/admin/billing/settings", fetcher);

  async function create(item: CatalogItem) {
    if (!window.confirm(`Create "${item.name}" in your LIVE Stripe account at ${usd(item.amount_cents)}${item.type === "recurring" ? "/month" : ""} with lookup key ${item.lookup_key}?\n\nOnly do this if it doesn't already exist under another name.`)) return;
    setCreating(item.key);
    try {
      await post(`/api/admin/billing/catalog/${item.key}/create`, { confirm: true });
      await mutate();
      toast("Created in Stripe");
    } catch (e) {
      toast((e as Error).message, "error");
    } finally {
      setCreating(null);
    }
  }

  return (
    <Card className="min-w-0">
      <CardHeader
        title="Stripe catalog"
        description="Each item checked against Stripe (amount, currency, type, active)"
        action={
          <Button size="sm" variant="ghost" onClick={() => void mutate()} loading={isValidating}>
            <RefreshCw className="h-3.5 w-3.5" /> Recheck
          </Button>
        }
      />
      {settings && (
        <div className="flex flex-wrap gap-4 border-b border-zinc-100 px-5 py-3 text-xs">
          <Status ok={settings.stripe_ready} label={settings.stripe_ready ? "Stripe connected" : "Stripe not connected"} />
          <Status ok={settings.webhook_ready} label={settings.webhook_ready ? "Webhook active" : "Webhook not set up"} />
        </div>
      )}
      {!data ? (
        <div className="flex justify-center py-8">
          <Spinner />
        </div>
      ) : (
        <ul className="divide-y divide-zinc-100">
          {data.items.map((i) => (
            <li key={i.key} className="flex flex-wrap items-center gap-2 px-5 py-2.5 text-sm">
              <span className="min-w-0 flex-1">
                <span className="block font-medium text-zinc-800">
                  {i.name} <span className="font-normal text-zinc-500">· {usd(i.amount_cents)}{i.type === "recurring" ? "/mo" : ""}</span>
                </span>
                <span className="block truncate text-xs text-zinc-500">{i.price_id ?? i.lookup_key} — {i.detail}</span>
              </span>
              <Badge tone={STATUS_TONE[i.status]}>{i.status}</Badge>
              {i.status === "missing" && data.stripe_ready && (
                <Button size="sm" onClick={() => void create(i)} loading={creating === i.key}>
                  Create in Stripe
                </Button>
              )}
            </li>
          ))}
        </ul>
      )}
    </Card>
  );
}

function FailuresCard() {
  const { data } = useSWR<Failures>("/api/admin/billing/failures", fetcher, { refreshInterval: 60000 });
  if (!data) return null;
  const none = !data.webhook_failures.length && !data.payment_failures.length && !data.auto_recharge_errors.length;
  return (
    <Card className="min-w-0">
      <CardHeader title="Payment problems" description="Failed payments, auto-recharge errors and webhook failures" />
      {none ? (
        <p className="px-5 py-4 text-sm text-zinc-500">Nothing needs attention.</p>
      ) : (
        <div className="flex flex-col gap-3 p-5 text-sm">
          {data.payment_failures.map((p) => (
            <Notice key={p.id} tone="red">
              <Link href={`/admin/accounts/${p.org_id}`} className="font-medium underline">{p.org_name}</Link> — {p.kind.replace("_", " ")} {usd(p.amount_cents)} failed
              {p.error ? `: ${p.error}` : ""} ({fmtDateTime(p.at)})
            </Notice>
          ))}
          {data.auto_recharge_errors.map((r) => (
            <Notice key={r.org_id} tone="amber">
              <Link href={`/admin/accounts/${r.org_id}`} className="font-medium underline">{r.org_name}</Link> auto-recharge: {r.error}
              {!r.enabled ? " (turned off)" : ""}
            </Notice>
          ))}
          {data.webhook_failures.map((w) => (
            <Notice key={w.id} tone="red">
              Webhook {w.type} ({w.id}) failed: {w.error} — Stripe retries automatically. {fmtDateTime(w.at)}
            </Notice>
          ))}
        </div>
      )}
    </Card>
  );
}

function Status({ ok, label }: { ok: boolean; label: string }) {
  return (
    <span className="flex items-center gap-1.5">
      {ok ? <CheckCircle2 className="h-3.5 w-3.5 text-emerald-600" /> : <CircleAlert className="h-3.5 w-3.5 text-amber-500" />}
      {label}
    </span>
  );
}
