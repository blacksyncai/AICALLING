"use client";

import { useState } from "react";
import useSWR from "swr";
import { Button, Field, Input, Select } from "@/components/ui";
import { del, fetcher, post, put } from "@/lib/api";

type LlmSettings = { mistral_key_set: boolean; key_hint: string | null; fallback_model: string; fallback_choices: string[] };

/** The account's own Mistral key: Mistral-model agents then run on it, with a BlackSync fallback model. */
export function OwnModelKey() {
  const { data, mutate, error } = useSWR<LlmSettings>("/api/settings/llm", fetcher);
  const [key, setKey] = useState("");
  const [msg, setMsg] = useState("");
  const [busy, setBusy] = useState(false);
  if (error || !data) return null;

  async function run(fn: () => Promise<unknown>, ok: string) {
    setBusy(true);
    setMsg("");
    try {
      await fn();
      await mutate();
      setKey("");
      setMsg(ok);
    } catch (e) {
      setMsg((e as Error).message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="space-y-3 rounded-xl border border-zinc-200 p-4">
      <div>
        <div className="text-sm font-medium text-zinc-900">Use your own Mistral API key (optional)</div>
        <p className="text-xs text-zinc-500">
          Agents on a Mistral model then run on your key, for the whole account. If your key fails on a call, the agent switches to the
          fallback model below so the caller never hears silence.
        </p>
      </div>
      <div className="grid gap-3 sm:grid-cols-2">
        <Field label="Mistral API key" hint={data.mistral_key_set ? `Saved (${data.key_hint}). Paste a new one to replace it.` : "Checked with Mistral before it's saved; stored encrypted."}>
          <Input type="password" autoComplete="off" value={key} placeholder={data.mistral_key_set ? "•••••••• saved" : "Paste key"} onChange={(e) => setKey(e.target.value)} />
        </Field>
        <Field label="Fallback model (BlackSync's key)">
          <Select value={data.fallback_model} onChange={(e) => void run(() => put("/api/settings/llm", { fallback_model: e.target.value }), "Fallback saved.")}>
            {data.fallback_choices.map((m) => <option key={m} value={m}>{m}</option>)}
          </Select>
        </Field>
      </div>
      <div className="flex flex-wrap items-center gap-2">
        <Button onClick={() => void run(() => put("/api/settings/llm", { mistral_api_key: key }), "Key saved.")} disabled={!key.trim()} loading={busy}>Save key</Button>
        {data.mistral_key_set && (
          <>
            <Button variant="secondary" onClick={() => void run(async () => { const r = await post<{ ok: boolean; message: string }>("/api/settings/llm/test", {}); if (!r.ok) throw new Error(r.message); }, "Key works.")}>Test</Button>
            <Button variant="secondary" onClick={() => void run(() => del("/api/settings/llm"), "Key removed.")}>Remove</Button>
          </>
        )}
        {msg && <span className="text-sm text-zinc-600">{msg}</span>}
      </div>
    </div>
  );
}
