"use client";

import { useEffect, useState } from "react";
import useSWR from "swr";
import { useToast } from "@/components/toast";
import { Button, Card, CardHeader, Field, Input, Toggle } from "@/components/ui";
import { fetcher, patch } from "@/lib/api";

/** Account-wide calling limits: the most calls one contact can get across every campaign and all its numbers. */
export function CallingLimitsCard({ canManage }: { canManage: boolean }) {
  const toast = useToast();
  const { data, mutate } = useSWR<{ max_dials_per_contact: number | null; redact_sensitive?: boolean }>("/api/account/org", fetcher);
  const [value, setValue] = useState("");
  const [busy, setBusy] = useState(false);
  useEffect(() => { if (data) setValue(data.max_dials_per_contact ? String(data.max_dials_per_contact) : ""); }, [data]);
  if (!data) return null;
  const current = data.max_dials_per_contact ? String(data.max_dials_per_contact) : "";

  async function save() {
    setBusy(true);
    try {
      await mutate(await patch("/api/account/org", { max_dials_per_contact: value.trim() ? Number(value) : 0 }), { revalidate: false });
      toast(value.trim() ? `Each contact gets at most ${value} calls` : "No per-contact call limit");
    } catch (e) {
      toast((e as Error).message, "error");
    } finally {
      setBusy(false);
    }
  }

  return (
    <Card>
      <CardHeader
        title="Calling limits"
        description="Applies across every campaign and all of a contact's numbers, including retries on other numbers. Do-not-call numbers are never dialed from any campaign."
      />
      <div className="flex flex-col gap-3 p-5 sm:flex-row sm:items-end">
        <Field label="Most calls per contact" hint="Leave empty for no limit." className="min-w-0 flex-1">
          <Input type="number" min={1} max={100} value={value} onChange={(e) => setValue(e.target.value)}
                 placeholder="No limit" disabled={!canManage} />
        </Field>
        {canManage && <Button variant="primary" loading={busy} disabled={value === current} onClick={() => void save()}>Save</Button>}
      </div>
      <div className="border-t border-zinc-100 p-5">
        <Toggle
          checked={data.redact_sensitive !== false}
          onChange={async (v) => {
            if (!canManage) return;
            try {
              await mutate(await patch("/api/account/org", { redact_sensitive: v }), { revalidate: false });
              toast(v ? "Card and social security numbers are hidden" : "Card and social security numbers are no longer hidden");
            } catch (e) {
              toast((e as Error).message, "error");
            }
          }}
          label="Hide card and social security numbers"
          description="If a caller reads out a card number or social security number, your agents never hear it and it never appears in transcripts, summaries or your CRM. Recordings still contain the audio."
        />
      </div>
    </Card>
  );
}
