"use client";

import Link from "next/link";
import { useState } from "react";
import useSWR from "swr";
import { del, fetcher, patch, post } from "@/lib/api";
import { Button, Card, Input, Select } from "@/components/ui";

const path = "/api/lc-numbers";
type Inventory = {
  enabled: boolean; connected?: boolean; ready: boolean; location?: string;
  targets?: Record<string, string>;
  numbers: { id: string; number: string; label: string; status: string; error: string; code?: string; destination?: string }[];
};

export function YourNumbers({ refresh }: { refresh: () => void }) {
  const { data, mutate, error } = useSWR<Inventory>(path, fetcher, {
    refreshInterval: (d) => d?.numbers?.some(n => ["calling", "requesting", "queued"].includes(n.status)) ? 2000 : 0,
  });
  const [text, setText] = useState("");
  const [label, setLabel] = useState("");
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState("");
  if (error) return <p role="alert">Unable to load your own numbers.</p>;
  if (!data) return null;
  const pending = (data.numbers ?? []).filter(n => ["pending", "failed"].includes(n.status));
  async function run(action: () => Promise<unknown>) {
    setBusy(true);
    setNotice("");
    try {
      await action();
      await mutate();
      refresh();
    } catch (e) {
      setNotice((e as Error).message);
    } finally {
      setBusy(false);
    }
  }
  if (!data.connected) return <Card className="mb-6 space-y-3 p-5 text-sm">
    <h2 className="text-lg font-semibold">Use your own numbers</h2>
    <p>BlackSync’s Twilio account carries outbound calls using your verified LC caller ID. BlackSync phone and AI charges apply.</p>
    <p>Keep your LC Phone lines in HighLevel and let your agents call from them here. Connect your HighLevel / LeadConnector location to start.</p>
    <Link className="inline-block font-medium underline" href="/integrations/highlevel">Connect GoHighLevel / LeadConnector</Link>
  </Card>;
  if (!data.enabled) return <Card className="mb-6 space-y-3 p-5 text-sm">
    <h2 className="text-lg font-semibold">Use your own numbers</h2>
    <p>BlackSync’s Twilio account carries outbound calls using your verified LC caller ID. BlackSync phone and AI charges apply.</p>
    <p>Connected to location <span className="font-mono">{data.location}</span>. Turn this on to import the numbers you already own and verify each one before calling.</p>
    <Button disabled={busy} onClick={() => void run(() => post(path + "/enable", {}))}>Turn on my own numbers</Button>
    {!data.ready && <p role="alert">Carrier verification needs setup by BlackSync support.</p>}
    <p role="status">{notice}</p>
  </Card>;
  const targets = data.targets ?? {};
  function add(inventory: boolean) {
    void run(async () => {
      const result = await post<{ added: number; invalid: string[] }>(path, {
        inventory, label, numbers: inventory ? [] : text.split(/[\n,;]/).map(n => n.trim()).filter(Boolean),
      });
      setNotice(`Added ${result.added}.` + (result.invalid.length ? " Check these numbers: " + result.invalid.join(", ") : ""));
      if (!inventory) setText(result.invalid.join("\n"));
    });
  }
  function verify(ids: string[]) {
    if (window.confirm(`Start verification calls to ${ids.length} LC Phone number(s)? Only continue if you control these numbers and can answer now.`))
      void run(() => post(path + "/verify", { ids }));
  }
  return <Card className="mb-6 space-y-4 p-5 text-sm">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <h2 className="text-lg font-semibold">Your own numbers</h2>
      <button className="text-zinc-500 underline" disabled={busy} onClick={() => {
        if (window.confirm("Stop calling from your own LC Phone numbers? Agents set to call from one go back to your default number."))
          void run(() => del(path + "/enable"));
      }}>Turn off</button>
    </div>
    <p>BlackSync’s Twilio account carries calls using your verified LC caller ID. BlackSync phone and AI charges apply. Connecting a location lets you import numbers. Verify each one separately before calling.</p>
    <Link className="inline-block font-medium underline" href="/integrations/highlevel">
      {data.location ? "Manage HighLevel location · " + data.location : "Connect GoHighLevel / LeadConnector"}
    </Link>
    {data.location && <>
      <div className="grid gap-3 sm:grid-cols-2">
        <textarea className="rounded-lg border p-3" aria-label="LC Phone numbers" rows={3} placeholder="Paste one LC number per line, including country code" value={text} onChange={e => setText(e.target.value)} />
        <div className="space-y-3">
          <Input aria-label="Label" placeholder="Optional label" value={label} onChange={e => setLabel(e.target.value)} />
          <div className="flex flex-wrap gap-2">
            <Button disabled={busy || !text.trim()} onClick={() => add(false)}>Add numbers</Button>
            <Button disabled={busy} onClick={() => add(true)}>Import from HighLevel</Button>
          </div>
        </div>
      </div>
      <p>Answer each verification call and enter the code shown here on your keypad. Calls are queued. Outside caller IDs can receive weaker attestation and spam labels, even after verification.</p>
      {!data.ready && <p role="alert">Carrier verification needs setup by BlackSync support.</p>}
      {!!pending.length && <Button disabled={busy || !data.ready} onClick={() => verify(pending.map(n => n.id))}>Verify pending numbers ({pending.length})</Button>}
      <p role="status">{notice}</p>
      <p>For incoming calls, start an inbound campaign with the desired agent. Choose its destination below, then set forwarding in HighLevel under Settings → Phone Numbers. Use a separate destination per line if your carrier omits the original dialed number.</p>
      {data.numbers.map(n => <div key={n.id} className="flex flex-wrap items-center gap-3 border-t pt-3">
        <div className="min-w-44 flex-1">
          <strong>{n.number}</strong> {n.label}
          <p aria-live="polite">{n.status} {n.code && <strong> · Enter {n.code}</strong>} {n.error}</p>
        </div>
        <label>Forward to
          <Select value={n.destination ?? ""} disabled={busy} onChange={e => void run(() => patch(path + "/" + n.id, { destination: e.target.value || null }))}>
            <option value="">Select inbound line</option>
            {Object.entries(targets).map(([number, agent]) => <option key={number} value={number}>{number} · {agent}</option>)}
          </Select>
        </label>
        {pending.includes(n) && <Button disabled={busy || !data.ready} onClick={() => verify([n.id])}>{n.status === "failed" ? "Retry" : "Verify"}</Button>}
        <button className="text-red-700 underline" disabled={busy} onClick={() => {
          if (window.confirm("Remove " + n.number + " from BlackSync? Update any campaign pools and forwarding in GHL.")) void run(() => del(path + "/" + n.id));
        }}>Remove</button>
      </div>)}
    </>}
  </Card>;
}
