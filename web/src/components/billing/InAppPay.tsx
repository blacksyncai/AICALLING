"use client";

import { Elements, PaymentElement, useElements, useStripe } from "@stripe/react-stripe-js";
import { loadStripe, type Stripe } from "@stripe/stripe-js";
import { CreditCard, Lock, Plus, Star, Trash2 } from "lucide-react";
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

// ── Add a card ────────────────────────────────────────────────────────────────

function AddCardForm({ onDone, makeDefault }: { onDone: (pmId: string | null) => void; makeDefault: boolean }) {
  const stripe = useStripe();
  const elements = useElements();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function save(e: React.FormEvent) {
    e.preventDefault();
    if (!stripe || !elements) return;
    setBusy(true);
    setError(null);
    const { error: err, setupIntent } = await stripe.confirmSetup({
      elements, redirect: "if_required", confirmParams: { return_url: window.location.href },
    });
    if (err) {
      setError(err.message ?? "That card couldn't be saved.");
      setBusy(false);
      return;
    }
    const pmId = typeof setupIntent?.payment_method === "string" ? setupIntent.payment_method : setupIntent?.payment_method?.id ?? null;
    if (pmId && makeDefault) {
      try { await post(`${PM_KEY}/${pmId}/default`); } catch { /* the card is saved either way */ }
    }
    await mutate(PM_KEY);
    onDone(pmId);
  }

  return (
    <form onSubmit={save} className="flex flex-col gap-4">
      <PaymentElement options={{ layout: "tabs" }} />
      {error && <p className="text-sm text-red-600">{error}</p>}
      <p className="flex items-center gap-1.5 text-xs text-zinc-500">
        <Lock className="h-3.5 w-3.5" /> Saved securely by Stripe. BlackSync never sees your card number.
      </p>
      <Button variant="primary" loading={busy} disabled={!stripe}>Save card</Button>
    </form>
  );
}

export function AddCardModal({ open, onClose, onAdded }: { open: boolean; onClose: () => void; onAdded?: (pmId: string | null) => void }) {
  const { data } = usePaymentMethods();
  const [secret, setSecret] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!open) { setSecret(null); setError(null); return; }
    post<{ client_secret: string }>(`${PM_KEY}/setup`).then((r) => setSecret(r.client_secret)).catch((e) => setError((e as Error).message));
  }, [open]);

  const pk = data?.publishable_key;
  return (
    <Modal open={open} onClose={onClose} title="Add a card">
      {error ? <p className="text-sm text-red-600">{error}</p> : !secret || !pk ? (
        <div className="flex justify-center py-10"><Spinner /></div>
      ) : (
        <Elements stripe={stripeFor(pk)} options={{ clientSecret: secret, appearance: { theme: "stripe", variables: { colorPrimary: "#ec653c", borderRadius: "10px" } } }}>
          <AddCardForm makeDefault={!(data?.cards.length)} onDone={(pmId) => { onAdded?.(pmId); onClose(); }} />
        </Elements>
      )}
    </Modal>
  );
}

// ── Pay with a saved card ─────────────────────────────────────────────────────

export interface PayRequest { kind: "credit_pack" | "lookup_funds"; key: string; amountCents: number; label: string; code?: string }

type PayResult = { status: "paid" | "requires_action" | "processing"; purchase_id: string; client_secret?: string };

function PayModal({ req, onClose, onPaid }: { req: PayRequest | null; onClose: () => void; onPaid: (req: PayRequest) => void }) {
  const toast = useToast();
  const { data } = usePaymentMethods();
  const [cardId, setCardId] = useState<string | null>(null);
  const [adding, setAdding] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const cards = data?.cards ?? [];

  useEffect(() => {
    if (req) { setError(null); setBusy(false); }
  }, [req]);
  useEffect(() => {
    if (!cards.some((c) => c.id === cardId)) setCardId((cards.find((c) => c.default) ?? cards[0])?.id ?? null);
  }, [cards, cardId]);

  async function pay() {
    if (!req || !cardId || !data?.publishable_key) return;
    setBusy(true);
    setError(null);
    try {
      let res = await post<PayResult>("/api/billing/pay", { kind: req.kind, key: req.key, payment_method_id: cardId, ...(req.code ? { code: req.code } : {}) });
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

  return (
    <>
      <Modal open={!!req && !adding} onClose={onClose} title={req ? `Buy ${req.label}` : ""}>
        {req && (
          <div className="flex flex-col gap-4">
            <div className="flex items-baseline justify-between rounded-xl bg-zinc-50 px-4 py-3">
              <span className="text-sm text-zinc-600">{req.label}</span>
              <span className="font-display text-xl font-semibold tabular-nums">{usd(req.amountCents)}</span>
            </div>
            {cards.length === 0 ? (
              <p className="text-sm text-zinc-600">Add a card to pay. It&apos;s saved for next time.</p>
            ) : (
              <div className="flex flex-col gap-2">
                {cards.map((c) => (
                  <label key={c.id} className={`flex cursor-pointer items-center gap-3 rounded-xl border px-4 py-3 ${cardId === c.id ? "border-brand-500 bg-brand-50/50" : "border-zinc-200 hover:bg-zinc-50"}`}>
                    <input type="radio" name="card" className="accent-brand-600" checked={cardId === c.id} onChange={() => setCardId(c.id)} />
                    <CreditCard className="h-4 w-4 text-zinc-500" />
                    <span className="flex-1 text-sm font-medium text-zinc-800">{cardLabel(c)}</span>
                    <span className="text-xs text-zinc-500">{c.exp_month}/{String(c.exp_year ?? "").slice(-2)}</span>
                  </label>
                ))}
              </div>
            )}
            <button type="button" onClick={() => setAdding(true)} className="flex items-center gap-1.5 self-start text-sm font-medium text-brand-700 hover:underline">
              <Plus className="h-4 w-4" /> {cards.length ? "Use a new card" : "Add a card"}
            </button>
            {error && <p className="text-sm text-red-600">{error}</p>}
            <Button variant="primary" loading={busy} disabled={!cardId} onClick={() => void pay()}>
              <Lock className="h-4 w-4" /> Pay {usd(req.amountCents)}
            </Button>
            <p className="text-center text-xs text-zinc-500">Charged now to the card above. Payments are processed by Stripe.</p>
          </div>
        )}
      </Modal>
      <AddCardModal open={adding} onClose={() => setAdding(false)} onAdded={(pmId) => { if (pmId) setCardId(pmId); }} />
    </>
  );
}

/** One-click buying. `start(req)` returns false when in-app payments are off (use the regular checkout instead). */
export function useInAppPay(onPaid: (req: PayRequest) => void) {
  const { data } = usePaymentMethods();
  const [req, setReq] = useState<PayRequest | null>(null);
  const start = useCallback((r: PayRequest) => {
    if (!data?.enabled) return false;
    setReq(r);
    return true;
  }, [data?.enabled]);
  const modal = <PayModal req={req} onClose={() => setReq(null)} onPaid={onPaid} />;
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
              <CreditCard className="h-4 w-4 text-zinc-500" />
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
      <AddCardModal open={adding} onClose={() => setAdding(false)} />
    </div>
  );
}
