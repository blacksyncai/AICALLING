/** Percent a pack saves per credit against the smallest pack ("Save 28%"); 0 for the smallest itself. */
export function packSavings(packs: { credits: number; amount_cents: number }[], p: { credits: number; amount_cents: number }): number {
  const base = packs.reduce<{ credits: number; amount_cents: number } | null>((m, x) => (!m || x.credits < m.credits ? x : m), null);
  if (!base || !base.credits || !p.credits || base === p) return 0;
  const pct = Math.round((1 - p.amount_cents / p.credits / (base.amount_cents / base.credits)) * 100);
  return pct > 0 ? pct : 0;
}
