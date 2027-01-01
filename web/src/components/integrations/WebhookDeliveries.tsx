"use client";

import { ChevronDown, RotateCw } from "lucide-react";
import { useState } from "react";
import useSWR from "swr";
import { Badge, Button, Spinner } from "@/components/ui";
import { useToast } from "@/components/toast";
import { fetcher, post } from "@/lib/api";
import type { WebhookEvent } from "@/lib/types";
import { cn, formatDateTime, timeAgo } from "@/lib/utils";
import { EVENT_LABEL } from "./shared";

type Delivery = {
  id: string;
  event: WebhookEvent;
  event_id: string;
  status: "pending" | "delivered" | "failed";
  attempts: number;
  last_status: number | null;
  last_error: string | null;
  created_at: string;
  next_attempt_at: string | null;
  about: string | null;
};

const TONE = { delivered: "green", pending: "amber", failed: "red" } as const;
const WORD = { delivered: "Delivered", pending: "Retrying", failed: "Failed" } as const;

/** The webhook's recent events with their result, and a Resend for any that didn't arrive. */
export function WebhookDeliveries({ webhookId, active }: { webhookId: string; active: boolean }) {
  const [open, setOpen] = useState(false);
  const toast = useToast();
  const [busy, setBusy] = useState<string | null>(null);
  const { data, mutate } = useSWR<{ deliveries: Delivery[] }>(
    open ? `/api/integrations/webhooks/${webhookId}/deliveries` : null,
    fetcher,
    { refreshInterval: open ? 15000 : 0 },
  );

  const resend = async (d: Delivery) => {
    setBusy(d.id);
    try {
      const r = await post<Delivery>(`/api/integrations/webhooks/${webhookId}/deliveries/${d.id}/resend`);
      toast(r.status === "delivered" ? "Sent again — delivered" : r.status === "pending" ? "Sent again — it'll keep retrying" : "Sent again, but it didn't go through", r.status === "failed" ? "error" : undefined);
      await mutate();
    } catch (e) {
      toast((e as Error).message, "error");
    } finally {
      setBusy(null);
    }
  };

  return (
    <div className="mt-3 border-t border-zinc-100 pt-2">
      <button type="button" onClick={() => setOpen((o) => !o)} className="inline-flex items-center gap-1 text-xs font-medium text-zinc-600 hover:text-zinc-900" aria-expanded={open}>
        Recent deliveries
        <ChevronDown className={cn("h-3.5 w-3.5 transition-transform", open && "rotate-180")} />
      </button>
      {open &&
        (!data ? (
          <div className="flex justify-center py-3">
            <Spinner />
          </div>
        ) : data.deliveries.length === 0 ? (
          <p className="py-2 text-xs text-zinc-500">No events in the last 7 days. Test sends aren&apos;t listed here.</p>
        ) : (
          <ul className="mt-2 divide-y divide-zinc-100 rounded-lg border border-zinc-200 text-xs">
            {data.deliveries.map((d) => (
              <li key={d.id} className="flex flex-wrap items-center gap-x-3 gap-y-1 px-3 py-2">
                <Badge tone={TONE[d.status]}>{WORD[d.status]}</Badge>
                <span className="min-w-[55%] flex-1 truncate text-zinc-700 sm:min-w-0">
                  {EVENT_LABEL[d.event] ?? d.event}
                  {d.about && <span className="text-zinc-400"> · {d.about}</span>}
                </span>
                <span className="text-zinc-400" title={d.last_error ?? undefined}>
                  {d.last_status ?? (d.last_error ? "no answer" : "")}
                  {d.attempts > 1 && ` · ${d.attempts} tries`}
                </span>
                <span className="text-zinc-400" title={formatDateTime(d.created_at)}>{timeAgo(d.created_at)}</span>
                {d.status === "failed" && active && (
                  <Button size="sm" variant="ghost" onClick={() => void resend(d)} loading={busy === d.id}>
                    {busy !== d.id && <RotateCw className="h-3 w-3" />} Resend
                  </Button>
                )}
              </li>
            ))}
          </ul>
        ))}
    </div>
  );
}
