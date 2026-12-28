"use client";

import { useState } from "react";
import useSWR from "swr";
import { del, fetcher, post, put } from "@/lib/api";
import { Button, Card, Input, Select } from "@/components/ui";

const path = "/api/voice-connection";
type Connection = {
  connected: boolean; provider: string; account_sid: string; address: string; auth_username: string;
  numbers: string[]; account_label: string; last_error: string | null; verified_at: string | null;
};

export function OwnCarrier({ refresh }: { refresh: () => void }) {
  const { data, mutate, error } = useSWR<Connection>(path, fetcher);
  const [provider, setProvider] = useState("twilio");
  const [sid, setSid] = useState("");
  const [secret, setSecret] = useState("");
  const [password, setPassword] = useState("");
  const [address, setAddress] = useState("");
  const [username, setUsername] = useState("");
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState("");

  if (error) return <p role="alert">Unable to load your carrier.</p>;
  if (!data) return null;

  const numbers = () => text.split(/[\n,;]/).map(n => n.trim()).filter(Boolean);
  async function run(action: () => Promise<unknown>) {
    setBusy(true);
    setNotice("");
    try {
      await action();
      setSecret(""); setPassword(""); setText("");
      await mutate();
      refresh();
    } catch (e) {
      setNotice((e as Error).message);
    } finally {
      setBusy(false);
    }
  }
  function connect() {
    void run(() => put(path, {
      provider, account_sid: provider === "twilio" ? sid : "", secret: provider === "twilio" ? secret : password,
      address, auth_username: username, sip_password: provider === "twilio" ? password : "",
      numbers: numbers(),
    }));
  }
  function saveNumbers() {
    void run(() => post(path + "/numbers", { numbers: numbers() }));
  }

  if (!data.connected) return <Card className="mb-6 space-y-4 p-5 text-sm">
    <h2 className="text-lg font-semibold">Call from your own carrier</h2>
    <p>Connect the phone provider you already pay for and your calls go out through it, with your numbers as the caller ID. Your carrier bills calls made with these numbers. BlackSync charges for AI usage.</p>
    <div className="grid gap-3 sm:grid-cols-2">
      <label className="space-y-1">Provider
        <Select value={provider} onChange={e => { setProvider(e.target.value); setSecret(""); setPassword(""); setAddress(""); setUsername(""); }}>
          <option value="twilio">Twilio</option>
          <option value="sip">Another SIP provider (requires approval)</option>
        </Select>
      </label>
      {provider === "twilio" ? <>
        <label className="space-y-1">Account SID
          <Input value={sid} onChange={e => setSid(e.target.value)} placeholder="AC…" aria-label="Account SID" />
        </label>
        <label className="space-y-1">Auth Token
          <Input type="password" value={secret} onChange={e => setSecret(e.target.value)} aria-label="Auth Token" />
        </label>
        <p className="text-xs text-zinc-500">Create an Elastic SIP trunk in Twilio and attach a credential list under Termination. Enter that list’s username and password below. With one trunk you can leave the address blank. Leave numbers blank to import up to 200 voice numbers.</p>
      </> : <p>Contact support to approve your SIP host and numbers first.</p>}
        <label className="space-y-1">SIP address
          <Input value={address} onChange={e => setAddress(e.target.value)} placeholder={provider === "twilio" ? "acme.pstn.twilio.com" : "sip.telnyx.com"} aria-label="SIP address" />
        </label>
        <label className="space-y-1">SIP username
          <Input value={username} onChange={e => setUsername(e.target.value)} aria-label="SIP username" />
        </label>
        <label className="space-y-1">SIP password
          <Input type="password" value={password} onChange={e => setPassword(e.target.value)} aria-label="SIP password" />
        </label>
    </div>
    <label className="block space-y-1">Your numbers, one per line
      <textarea className="w-full rounded-lg border p-3" rows={3} value={text} onChange={e => setText(e.target.value)} aria-label="Your numbers" placeholder="+14155550123" />
    </label>
    <Button disabled={busy} onClick={connect}>Connect my carrier</Button>
    <p role="status">{notice}</p>
  </Card>;

  return <Card className="mb-6 space-y-4 p-5 text-sm">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <h2 className="text-lg font-semibold">Your own carrier</h2>
      <button className="text-zinc-500 underline" disabled={busy} onClick={() => {
        if (window.confirm("Stop calling through your carrier? Calls go back to BlackSync's line until you connect again."))
          void run(() => del(path));
      }}>Disconnect</button>
    </div>
    <p><strong>{data.provider === "twilio" ? "Twilio" : "SIP provider"}</strong> · {data.address}
      {data.account_sid && <span className="text-zinc-500"> · {data.account_sid}</span>}</p>
    <p>{data.numbers.length ? "Calling from " + data.numbers.join(", ") : "No numbers yet — add the numbers you call from."}</p>
    <label className="block space-y-1">Your numbers, one per line
      <textarea className="w-full rounded-lg border p-3" rows={3} value={text} onChange={e => setText(e.target.value)} aria-label="Your numbers" placeholder={data.numbers.join("\n") || "+14155550123"} />
    </label>
    <div className="flex flex-wrap gap-2">
      <Button disabled={busy || !text.trim()} onClick={saveNumbers}>Save numbers</Button>
    </div>
    {data.last_error && <p role="alert">{data.last_error}</p>}
    <p role="status">{notice}</p>
  </Card>;
}
