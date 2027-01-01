"use client";

import { Search } from "lucide-react";
import { useEffect, useState } from "react";
import useSWR from "swr";
import { useToast } from "@/components/toast";
import { Button, Card, CardHeader, Field, Input, Select, Toggle } from "@/components/ui";
import { fetcher, post, put } from "@/lib/api";

interface LookupSettings {
  crm: string;
  url: string;
  secret: string;
  hold: boolean;
  hold_line: string;
  default_hold_line: string;
  enabled: boolean;
  budget_ms: number;
  hold_ms: number;
  crms: { key: string; name: string }[];
}

interface TestResult { found: boolean; sources?: string[]; ms?: number; fields?: Record<string, string>; notes?: string; within_instant_budget?: boolean }

/** Look up inbound callers in a connected CRM (like GoHighLevel) or the account's own URL before the agent speaks. */
export function CallerLookupCard() {
  const toast = useToast();
  const { data, mutate } = useSWR<LookupSettings>("/api/settings/caller-lookup", fetcher);
  const [url, setUrl] = useState("");
  const [line, setLine] = useState("");
  const [phone, setPhone] = useState("");
  const [test, setTest] = useState<TestResult | null>(null);
  const [testing, setTesting] = useState(false);

  useEffect(() => { if (data) { setUrl(data.url); setLine(data.hold_line); } }, [data?.url, data?.hold_line]); // eslint-disable-line react-hooks/exhaustive-deps

  async function save(patch: Record<string, unknown>) {
    try {
      const out = await put<LookupSettings>("/api/settings/caller-lookup", patch);
      await mutate({ ...(data as LookupSettings), ...out }, { revalidate: true });
    } catch (e) {
      toast((e as Error).message, "error");
    }
  }

  async function runTest() {
    setTesting(true); setTest(null);
    try { setTest(await post<TestResult>("/api/settings/caller-lookup/test", { phone })); }
    catch (e) { toast((e as Error).message, "error"); }
    finally { setTesting(false); }
  }

  if (!data) return null;
  return (
    <Card>
      <CardHeader
        title="Caller lookup"
        description="Before your agent says hello on an inbound call, look the caller up in your CRM or your own system, so it can greet them by name and use their details in the opening line."
        action={<Search className="h-5 w-5 text-zinc-400" />}
      />
      <div className="space-y-4 p-5">
        <Field label="Look up in your CRM" hint={data.crms.length ? undefined : "Connect GoHighLevel or another CRM under Integrations to use it here."}>
          <Select value={data.crm} onChange={(e) => void save({ crm: e.target.value })}>
            <option value="">Off</option>
            {data.crms.map((c) => <option key={c.key} value={c.key}>{c.name}</option>)}
          </Select>
        </Field>
        <Field label="Or ask your own URL" hint={<>We POST <code>{`{"caller_phone", "our_number"}`}</code>, signed with the secret below like webhooks (<code>X-BlackSync-Signature</code>). Reply with <code>{`{"found": true, "first_name", "full_name", "fields": {...}, "notes"}`}</code>.</>}>
          <div className="flex gap-2">
            <Input value={url} onChange={(e) => setUrl(e.target.value)} placeholder="https://your-system.com/blacksync/lookup" />
            <Button onClick={() => void save({ url })} disabled={url === data.url}>Save</Button>
          </div>
        </Field>
        {data.url && data.secret && (
          <Field label="Signing secret">
            <div className="flex gap-2">
              <Input readOnly value={data.secret} className="font-mono text-xs" />
              <Button onClick={() => void save({ new_secret: true })}>New secret</Button>
            </div>
          </Field>
        )}
        {data.enabled && (
          <>
            <Toggle checked={data.hold} onChange={(v) => void save({ hold: v })}
              label="Give slow lookups more time"
              description={`Lookups get ${data.budget_ms / 1000} seconds before the agent answers. With this on, if it isn't back by then, the agent says a short hold line and waits up to ${data.hold_ms / 1000} seconds more, then greets them with what it found.`} />
            {data.hold && (
              <Field label="Hold line">
                <div className="flex gap-2">
                  <Input value={line} onChange={(e) => setLine(e.target.value)} placeholder={data.default_hold_line} />
                  <Button onClick={() => void save({ hold_line: line })} disabled={line === data.hold_line}>Save</Button>
                </div>
              </Field>
            )}
            <Field label="Test a number" hint="Runs the lookup now, as an inbound call would. Nothing is called or saved.">
              <div className="flex gap-2">
                <Input value={phone} onChange={(e) => setPhone(e.target.value)} placeholder="+1 555 555 0100" />
                <Button onClick={() => void runTest()} loading={testing} disabled={!phone.trim()}>Look up</Button>
              </div>
            </Field>
            {test && (
              <div className="rounded-xl border border-zinc-200 p-3 text-sm">
                {test.found ? (
                  <>
                    <p className="font-medium text-zinc-900">
                      Found in {test.sources?.join(" and ")} · {test.ms} ms
                      {!test.within_instant_budget && <span className="text-amber-700"> (slower than {data.budget_ms / 1000} s: {data.hold ? "the agent will say the hold line" : "turn on \"Give slow lookups more time\""})</span>}
                    </p>
                    <p className="mt-1 text-xs text-zinc-500">Use these in your opening line as {"{{field}}"}:</p>
                    <div className="mt-1 grid gap-x-4 gap-y-0.5 text-xs sm:grid-cols-2">
                      {Object.entries(test.fields ?? {}).map(([k, v]) => (
                        <p key={k} className="truncate"><code className="text-zinc-500">{`{{${k}}}`}</code> {v}</p>
                      ))}
                    </div>
                    {test.notes && <p className="mt-2 text-xs text-zinc-600">Notes: {test.notes}</p>}
                  </>
                ) : <p className="text-zinc-600">No match for that number.</p>}
              </div>
            )}
          </>
        )}
      </div>
    </Card>
  );
}
