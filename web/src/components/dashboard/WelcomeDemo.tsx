"use client";

import { Headphones, X } from "lucide-react";
import Link from "next/link";
import { useEffect, useState } from "react";
import useSWR from "swr";
import { WebCallPanel } from "@/components/agent/WebCallPanel";
import { VoiceCards } from "@/components/builder/VoiceCards";
import type { VoicesResponse } from "@/components/builder/StepPersonality";
import { useToast } from "@/components/toast";
import { Card } from "@/components/ui";
import { fetcher, patch } from "@/lib/api";
import { useSession } from "@/lib/session";
import type { Agent, SettingsStatus } from "@/lib/types";

const key = (orgId: string) => `blacksync:welcome-demo-hidden:${orgId}`;

/** First visit: pick a voice for Synchro (the welcome demo agent) and talk to it in the browser. */
// Zain (Version 1) right after the selected voice on the demo.
const DEMO_PINNED = ["fishaudio:v_goYxyDbAUbfP"];
// Marissa, Zane, Tyler, Maddy (then Vivian, Mia). Vivian takes Lauren's place on the demo.
const DEMO_HOUSE = [
  "97f03c16-fab2-4747-b655-9caefbd68fcf",
  "67076421-33a2-4dc5-b8b3-49dfdea3ae69",
  "a825d201-a75b-4b03-8edb-3bf4471008cf", // Tyler, third option
  "b6818e33-e03d-4cc1-84fa-5774709ee8ab", // Maddy, fourth option
  "37f2ad99-0bb7-421c-aaaa-5a57f2f6699c",
  "26def8d4-b397-4d79-b5f1-d554d16ba4fe",
];

/** embedded: shown inside the getting-started checklist, without its own card and header. */
export function WelcomeDemo({ embedded = false }: { embedded?: boolean } = {}) {
  const { session } = useSession();
  const toast = useToast();
  const orgId = session?.org?.id;
  const [hidden, setHidden] = useState<boolean | null>(null);
  useEffect(() => {
    if (!orgId) return;
    try {
      setHidden(window.localStorage.getItem(key(orgId)) === "1");
    } catch {
      setHidden(false);
    }
  }, [orgId]);

  const on = hidden === false;
  const { data: agents, mutate } = useSWR<Agent[]>(on ? "/api/agents/" : null, fetcher);
  const { data: tests } = useSWR<{ total: number }>(on ? "/api/calls/?call_type=web&page_size=1" : null, fetcher);
  const { data: voices } = useSWR<VoicesResponse>(on ? "/api/settings/voices" : null, fetcher, { revalidateOnFocus: false });
  const { data: status } = useSWR<SettingsStatus>(on ? "/api/settings/status" : null, fetcher);
  const demo = agents?.find((a) => a.template === "welcome_demo");
  const [voice, setVoice] = useState<string | null>(null);

  // Shown until they've tried a browser test (or hide it).
  if (!on || !demo || !tests || tests.total > 0) return null;

  async function pickVoice(id: string) {
    if (!demo) return;
    setVoice(id);
    try {
      await patch(`/api/agents/${demo.id}`, { voice_id: id });
      await mutate();
    } catch (e) {
      setVoice(null);
      toast((e as Error).message, "error");
    }
  }

  function hide() {
    try {
      if (orgId) window.localStorage.setItem(key(orgId), "1");
    } catch {
      /* storage blocked — hides for this visit */
    }
    setHidden(true);
  }

  const body = (
    <div className={embedded ? "grid gap-5 pt-1 lg:grid-cols-[minmax(0,1fr)_minmax(0,1fr)]" : "grid gap-5 p-5 lg:grid-cols-[minmax(0,1fr)_minmax(0,1fr)]"}>
      <div className="min-w-0">
        <p className="mb-2 text-xs font-medium text-zinc-700">1. Choose a voice</p>
        <VoiceCards voices={voices} value={voice ?? demo.voice_id} language={demo.language || "en"} onChange={(id) => void pickVoice(id)} pinned={DEMO_PINNED} house={DEMO_HOUSE} />
      </div>
      <div className="min-w-0">
        <p className="mb-2 text-xs font-medium text-zinc-700">2. Say hi</p>
        <WebCallPanel agentId={demo.id} enabled={!!status?.capabilities.web_call} variables={{}} beforeStart={async () => true} />
        {!embedded && (
          <p className="mt-2 text-[11px] text-zinc-500">
            Want to change what it says? <Link href={`/agents/${demo.id}`} className="font-medium text-brand-700 hover:text-brand-800">Open it in the editor</Link>
          </p>
        )}
      </div>
    </div>
  );
  if (embedded) return body;

  return (
    <Card className="overflow-hidden">
      <div className="flex items-start gap-3 px-5 pt-5">
        <span className="brand-gradient flex h-9 w-9 shrink-0 items-center justify-center rounded-xl text-white shadow-sm">
          <Headphones className="h-4 w-4" />
        </span>
        <div className="min-w-0 flex-1">
          <h2 className="text-sm font-semibold text-zinc-900">Meet {demo.name}, your demo agent</h2>
          <p className="mt-0.5 text-xs text-zinc-500">
            Pick a voice, then talk to {demo.name} right here in your browser — it&apos;s exactly what your callers will hear. Test calls are free.
          </p>
        </div>
        <button
          type="button"
          onClick={hide}
          className="-mr-1 -mt-1 rounded-md p-1.5 text-zinc-400 hover:bg-zinc-100 hover:text-zinc-700"
          aria-label="Hide the demo agent card"
        >
          <X className="h-4 w-4" />
        </button>
      </div>
      {body}
    </Card>
  );
}
