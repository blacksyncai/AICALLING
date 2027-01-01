import { api } from "@/lib/api";

export type TrackEvent = "login" | "billing_viewed" | "credit_packs_viewed" | "credit_pack_selected";

/** Record a step toward buying credits (for BlackSync's sales alerts). Fire and forget: never blocks or errors. */
export function track(event: TrackEvent, pack?: string) {
  void api("/api/track", { method: "POST", body: JSON.stringify({ event, ...(pack ? { pack } : {}) }) }).catch(() => {});
}
