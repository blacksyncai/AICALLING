"use client";

import { Elements, PaymentElement, useElements, useStripe } from "@stripe/react-stripe-js";
import { loadStripe, type Stripe } from "@stripe/stripe-js";
import { Coins, ExternalLink, Lock, Plus, Star, Trash2, UserSearch } from "lucide-react";
import { useCallback, useEffect, useState } from "react";
import useSWR, { mutate } from "swr";
import { useToast } from "@/components/toast";
import { Badge, Button, Modal, Spinner } from "@/components/ui";
import { api, fetcher, post } from "@/lib/api";
import { usd } from "./types";

/**
 * Paying inside BlackSync with a card saved through Stripe (no redirect to a checkout page).
 * Card details go straight from Stripe's own form to Stripe; BlackSync only ever sees the brand and last 4.
 * Purchases are granted by the server from Stripe's answer, never from this page saying it paid.
 */

export interface SavedCard { id: string; brand: string | null; last4: string | null; exp_month: number | null; exp_year: number | null; wallet: string | null; default: boolean }
export interface PaymentMethods { enabled: boolean; publishable_key: string | null; cards: SavedCard[]; error?: string }

const PM_KEY = "/api/billing/payment-methods";
const stripes: Record<string, Promise<Stripe | null>> = {};
const stripeFor = (pk: string) => (stripes[pk] ??= loadStripe(pk));

export const cardLabel = (c: SavedCard) =>
  `${(c.wallet ? c.wallet.replace(/_/g, " ") : c.brand ?? "Card").replace(/^\w/, (x) => x.toUpperCase())} •••• ${c.last4 ?? ""}`;

export function usePaymentMethods() {
  return useSWR<PaymentMethods>(PM_KEY, fetcher);
}

// ── Shared pieces ─────────────────────────────────────────────────────────────

const APPEARANCE = {
  theme: "stripe" as const,
  variables: { colorPrimary: "#ec653c", borderRadius: "10px", fontSizeBase: "15px", spacingUnit: "4px" },
  rules: { ".Input": { boxShadow: "none", borderColor: "#e4e4e7" }, ".Input:focus": { borderColor: "#ec653c" } },
};

function TrustLine() {
  return (
    <p className="flex items-center justify-center gap-1.5 text-xs text-zinc-500">
      <Lock className="h-3.5 w-3.5 shrink-0" /> Saved securely by Stripe. BlackSync never sees your card number.
    </p>
  );
}

const MARKS: Record<string, string> = { apple_pay: "Apple", google_pay: "GPay", link: "Link", visa: "VISA", mastercard: "MC", amex: "AMEX", american_express: "AMEX", discover: "DISC" };

function BrandMark({ c }: { c: SavedCard }) {
  const mark = MARKS[c.wallet ?? ""] ?? MARKS[c.brand ?? ""] ?? (c.brand ?? "Card").slice(0, 4);
  return (
    <span className="flex h-7 w-11 shrink-0 items-center justify-center rounded-md border border-zinc-200 bg-white text-[10px] font-bold tracking-wide text-zinc-700 shadow-xs">
      {mark}
    </span>
  );
}

/** Stripe's own card form (the card number never touches BlackSync), with a setup secret fetched when it opens. */
function CardForm({ submitLabel, makeDefault, trust = true, onSaved }: {
  submitLabel: React.ReactNode; makeDefault: boolean; trust?: boolean; onSaved: (pmId: string) => Promise<void> | void;
}) {
  const { data } = usePaymentMethods();
  const [secret, setSecret] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    post<{ client_secret: string }>(`${PM_KEY}/setup`).then((r) => setSecret(r.client_secret)).catch((e) => setError((e as Error).message));
  }, []);
  const pk = data?.publishable_key;
  if (error) return <p className="rounded-lg bg-red-50 px-3 py-2 text-sm text-red-700">{error}</p>;
  if (!secret || !pk) return <div className="flex justify-center py-12"><Spinner /></div>;
  return (
    <Elements stripe={stripeFor(pk)} options={{ clientSecret: secret, appearance: APPEARANCE }}>
      <CardFormInner submitLabel={submitLabel} makeDefault={makeDefault} trust={trust} onSaved={onSaved} />
    </Elements>
  );
}

function CardFormInner({ submitLabel, makeDefault, trust, onSaved }: {
  submitLabel: React.ReactNode; makeDefault: boolean; trust: boolean; onSaved: (pmId: string) => Promise<void> | void;
}) {
  const stripe = useStripe();
  const elements = useElements();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function save(e: React.FormEvent) {
    e.preventDefault();
    if (!stripe || !elements) return;
    setBusy(true);
    setError(null);
    try {
      const { error: err, setupIntent } = await stripe.confirmSetup({
        elements, redirect: "if_required", confirmParams: { return_url: window.location.href },
      });
      if (err) throw new Error(err.message ?? "That card couldn't be saved.");
      const pmId = typeof setupIntent?.payment_method === "string" ? setupIntent.payment_method : setupIntent?.payment_method?.id;
      if (!pmId) throw new Error("That card couldn't be saved.");
      if (makeDefault) {
        try { await post(`${PM_KEY}/${pmId}/default`); } catch { /* the card is saved either way */ }
      }
      await mutate(PM_KEY);
      await onSaved(pmId);
    } catch (e2) {
      setError((e2 as Error).message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <form onSubmit={save} className="flex flex-col gap-4">
      <PaymentElement options={{ layout: "tabs", wallets: { applePay: "auto", googlePay: "auto" } }} />
      {error && <p className="rounded-lg bg-red-50 px-3 py-2 text-sm text-red-700">{error}</p>}
      <Button variant="primary" className="h-11 w-full text-[15px]" loading={busy} disabled={!stripe}>{submitLabel}</Button>
      {trust && <TrustLine />}
    </form>
  );
}

// ── Add a card ────────────────────────────────────────────────────────────────

export function AddCardModal({ open, onClose, onAdded }: { open: boolean; onClose: () => void; onAdded?: (pmId: string | null) => void }) {
  const { data } = usePaymentMethods();
  return (
    <Modal open={open} onClose={onClose} title="Add a payment method">
      {open && (
        <div className="flex flex-col gap-4">
          <p className="text-sm text-zinc-600">Save a card for purchases and auto-recharge. You can remove it any time under Billing → Invoices.</p>
          <CardForm submitLabel={<><Lock className="h-4 w-4" /> Save card</>} makeDefault={!(data?.cards.length)}
                    onSaved={(pmId) => { onAdded?.(pmId); onClose(); }} />
        </div>
      )}
    </Modal>
  );
}

// ── Pay ───────────────────────────────────────────────────────────────────────

export interface PayRequest { kind: "credit_pack" | "lookup_funds"; key: string; amountCents: number; label: string; code?: string }

type PayResult = { status: "paid" | "requires_action" | "processing"; purchase_id: string; client_secret?: string };

function PayModal({ req, onClose, onPaid, onHosted }: {
  req: PayRequest | null; onClose: () => void; onPaid: (req: PayRequest) => void; onHosted?: (req: PayRequest) => void;
}) {
  const toast = useToast();
  const { data } = usePaymentMethods();
  const [cardId, setCardId] = useState<string | null>(null);
  const [newCard, setNewCard] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const cards = data?.cards ?? [];
  const entering = newCard || cards.length === 0;

  useEffect(() => {
    if (req) { setError(null); setBusy(false); setNewCard(false); }
  }, [req]);
  useEffect(() => {
    if (!cards.some((c) => c.id === cardId)) setCardId((cards.find((c) => c.default) ?? cards[0])?.id ?? null);
  }, [cards, cardId]);

  async function pay(pmId: string | null) {
    if (!req || !pmId || !data?.publishable_key) return;
    setBusy(true);
    setError(null);
    try {
      let res = await post<PayResult>("/api/billing/pay", { kind: req.kind, key: req.key, payment_method_id: pmId, ...(req.code ? { code: req.code } : {}) });
      if (res.status === "requires_action" && res.client_secret) {
        // The bank wants to confirm it's you (3-D Secure): Stripe shows that check here, then the server re-reads the charge.
        const stripe = await stripeFor(data.publishable_key);
        const { error: err } = await stripe!.handleNextAction({ clientSecret: res.client_secret });
        if (err) throw new Error(err.message ?? "Your bank didn't confirm the payment. Nothing was charged.");
        res = await post<PayResult>(`/api/billing/pay/${res.purchase_id}/confirm`);
      }
      if (res.status === "paid") {
        toast(`Paid ${usd(req.amountCents)}. ${req.kind === "credit_pack" ? "Credits added." : "Balance added."}`, "success");
        onPaid(req);
        onClose();
      } else if (res.status === "processing") {
        toast("Payment is processing. It will show up in a moment.");
        onClose();
      } else {
        setError("Your bank didn't confirm the payment. Nothing was charged.");
      }
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }

  const payLabel = req ? <><Lock className="h-4 w-4" /> Pay {usd(req.amountCents)}</> : null;
  return (
    <Modal open={!!req} onClose={onClose} title="Checkout">
      {req && (
        <div className="flex flex-col gap-5">
          {/* Order summary */}
          <div className="overflow-hidden rounded-xl border border-zinc-200">
            <div className="flex items-center gap-3 bg-zinc-50/80 px-4 py-3.5">
              <span className="flex h-10 w-10 shrink-0 items-center justify-center rounded-lg bg-brand-50 text-brand-600 ring-1 ring-brand-100">
                {req.kind === "credit_pack" ? <Coins className="h-5 w-5" /> : <UserSearch className="h-5 w-5" />}
              </span>
              <span className="min-w-0 flex-1">
                <span className="block text-sm font-semibold text-zinc-900">{req.label}</span>
                <span className="block text-xs text-zinc-500">{req.kind === "credit_pack" ? "AI calling credits · never expire" : "Lead lookup balance"}{req.code ? ` · code ${req.code}` : ""}</span>
              </span>
              <span className="font-display text-lg font-semibold tabular-nums text-zinc-900">{usd(req.amountCents)}</span>
            </div>
            <div className="flex items-center justify-between border-t border-zinc-200 px-4 py-2.5 text-sm">
              <span className="text-zinc-600">Total due today</span>
              <span className="font-semibold tabular-nums text-zinc-900">{usd(req.amountCents)}</span>
            </div>
          </div>

          {/* Payment method */}
          <div className="flex flex-col gap-3">
            <div className="flex items-center justify-between">
              <span className="text-sm font-semibold text-zinc-900">{entering ? "Card details" : "Pay with"}</span>
              {newCard && cards.length > 0 && (
                <button type="button" onClick={() => setNewCard(false)} className="text-xs font-medium text-zinc-500 hover:text-zinc-900">Use a saved card</button>
              )}
            </div>
            {entering ? (
              <CardForm key={req.key} submitLabel={payLabel} makeDefault={cards.length === 0} trust={false}
                        onSaved={async (pmId) => { setCardId(pmId); setNewCard(false); await pay(pmId); }} />
            ) : (
              <>
                <div className="flex max-h-60 flex-col gap-2 overflow-y-auto">
                  {cards.map((c) => (
                    <label key={c.id} className={`flex cursor-pointer items-center gap-3 rounded-xl border px-3.5 py-3 transition-colors ${cardId === c.id ? "border-brand-500 bg-brand-50/40 ring-1 ring-brand-500" : "border-zinc-200 hover:border-zinc-300 hover:bg-zinc-50"}`}>
                      <input type="radio" name="card" className="sr-only" checked={cardId === c.id} onChange={() => setCardId(c.id)} />
                      <BrandMark c={c} />
                      <span className="min-w-0 flex-1">
                        <span className="block text-sm font-medium text-zinc-900">{cardLabel(c)}</span>
                        <span className="block text-xs text-zinc-500">Expires {c.exp_month}/{String(c.exp_year ?? "").slice(-2)}</span>
                      </span>
                      {c.default && <Badge tone="gray">Default</Badge>}
                      <span className={`flex h-4 w-4 items-center justify-center rounded-full border ${cardId === c.id ? "border-brand-600 bg-brand-600" : "border-zinc-300"}`}>
                        {cardId === c.id && <span className="h-1.5 w-1.5 rounded-full bg-white" />}
                      </span>
                    </label>
                  ))}
                </div>
                {!onHosted && (
                <button type="button" onClick={() => setNewCard(true)}
                        className="flex items-center justify-center gap-1.5 rounded-xl border border-dashed border-zinc-300 py-2.5 text-sm font-medium text-zinc-600 hover:border-zinc-400 hover:text-zinc-900">
                  <Plus className="h-4 w-4" /> Pay with a new card
                </button>
                )}
                <Button variant="primary" className="h-11 w-full text-[15px]" loading={busy} disabled={!cardId} onClick={() => void pay(cardId)}>
                  {payLabel}
                </Button>
              </>
            )}
            {error && <p className="rounded-lg bg-red-50 px-3 py-2 text-sm text-red-700">{error}</p>}
          </div>

          {onHosted && (
            <>
              <div className="flex items-center gap-3 text-xs text-zinc-400">
                <span className="h-px flex-1 bg-zinc-200" /> or <span className="h-px flex-1 bg-zinc-200" />
              </div>
              <Button className="h-10 w-full" disabled={busy} onClick={() => { const r = req; onClose(); onHosted(r); }}>
                <ExternalLink className="h-4 w-4" /> Pay with a new card on Stripe&apos;s secure page
              </Button>
            </>
          )}

          <div className="flex flex-col gap-1 border-t border-zinc-100 pt-4">
            <TrustLine />
            <p className="text-center text-[11px] text-zinc-400">You&apos;re charged {usd(req.amountCents)} once, now. Payments are processed by Stripe.</p>
          </div>
        </div>
      )}
    </Modal>
  );
}

/**
 * One-click buying. `start(req)` returns false when in-app payments are off (use the regular checkout instead).
 * `onHosted` sends the same purchase to Stripe's hosted payment page: used for anyone without a saved card,
 * for "Pay with a new card", and offered as the second option in the pop-up.
 */
export function useInAppPay(onPaid: (req: PayRequest) => void, onHosted?: (req: PayRequest) => void) {
  const { data } = usePaymentMethods();
  const [req, setReq] = useState<PayRequest | null>(null);
  const hasCard = !!data?.cards.length;
  const start = useCallback((r: PayRequest) => {
    if (!data?.enabled) return false;
    // First-time buyers (no saved card) pay on Stripe's full checkout page; the card is saved there for next time.
    if (!hasCard && onHosted) { onHosted(r); return true; }
    setReq(r);
    return true;
  }, [data?.enabled, hasCard, onHosted]);
  const modal = <PayModal req={req} onClose={() => setReq(null)} onPaid={onPaid} onHosted={onHosted} />;
  return { enabled: !!data?.enabled, start, modal };
}

// ── Saved cards (Invoices tab) ────────────────────────────────────────────────

export function SavedCards({ canManage }: { canManage: boolean }) {
  const toast = useToast();
  const { data } = usePaymentMethods();
  const [adding, setAdding] = useState(false);
  const [busy, setBusy] = useState<string | null>(null);
  if (!data?.enabled) return null;

  async function act(id: string, how: "default" | "remove") {
    if (how === "remove" && !window.confirm("Remove this card? Auto-recharge can't charge it after this.")) return;
    setBusy(id);
    try {
      const out = how === "default" ? await post<PaymentMethods>(`${PM_KEY}/${id}/default`)
        : await api<PaymentMethods>(`${PM_KEY}/${id}`, { method: "DELETE" });
      await mutate(PM_KEY, out, { revalidate: false });
      void mutate("/api/billing/invoices");
    } catch (e) {
      toast((e as Error).message, "error");
    } finally {
      setBusy(null);
    }
  }

  return (
    <div className="rounded-2xl border border-zinc-200 bg-white p-5">
      <div className="mb-3 flex items-center justify-between gap-3">
        <div>
          <div className="text-sm font-semibold text-zinc-900">Saved cards</div>
          <div className="text-xs text-zinc-500">Used for purchases in the app and auto-recharge.</div>
        </div>
        {canManage && <Button size="sm" onClick={() => setAdding(true)}><Plus className="h-4 w-4" /> Add card</Button>}
      </div>
      {data.error && <p className="text-sm text-red-600">{data.error}</p>}
      {data.cards.length === 0 ? <p className="text-sm text-zinc-500">No saved cards yet.</p> : (
        <ul className="flex flex-col divide-y divide-zinc-100">
          {data.cards.map((c) => (
            <li key={c.id} className="flex flex-wrap items-center gap-3 py-2.5">
              <BrandMark c={c} />
              <span className="text-sm font-medium text-zinc-800">{cardLabel(c)}</span>
              <span className="text-xs text-zinc-500">Expires {c.exp_month}/{c.exp_year}</span>
              {c.default && <Badge tone="green">Default</Badge>}
              {canManage && (
                <span className="ml-auto flex gap-1">
                  {!c.default && <Button size="sm" variant="ghost" loading={busy === c.id} onClick={() => void act(c.id, "default")}><Star className="h-3.5 w-3.5" /> Make default</Button>}
                  <Button size="sm" variant="ghost" loading={busy === c.id} onClick={() => void act(c.id, "remove")} aria-label="Remove card"><Trash2 className="h-3.5 w-3.5" /></Button>
                </span>
              )}
            </li>
          ))}
        </ul>
      )}
      <div className="mt-3 border-t border-zinc-100 pt-3"><TrustLine /></div>
      <AddCardModal open={adding} onClose={() => setAdding(false)} />
    </div>
  );
}
