/** Tiny pixel-art drawings for Sparky (the mascot and the building-block cards). */

const PALETTE: Record<string, string> = {
  o: "var(--color-brand-500)",
  O: "var(--color-brand-700)",
  y: "var(--color-brand-300)",
  w: "#ffffff",
  k: "var(--color-zinc-900)",
  g: "var(--color-zinc-300)",
  G: "var(--color-zinc-500)",
  e: "#10b981",
};

export function Pixel({ art, size = 48, className, title }: { art: string[]; size?: number; className?: string; title?: string }) {
  const rows = art.length;
  const cols = Math.max(...art.map((r) => r.length));
  return (
    <svg
      width={size}
      height={(size * rows) / cols}
      viewBox={`0 0 ${cols} ${rows}`}
      shapeRendering="crispEdges"
      className={className}
      role={title ? "img" : undefined}
      aria-label={title}
      aria-hidden={title ? undefined : true}
    >
      {art.flatMap((row, y) =>
        [...row].map((ch, x) =>
          PALETTE[ch] ? <rect key={`${x}-${y}`} x={x} y={y} width={1} height={1} fill={PALETTE[ch]} /> : null,
        ),
      )}
    </svg>
  );
}

// Sparky: a little lightning-bolt buddy.
export const SPARKY = [
  "......yy....",
  ".....yoo....",
  "....yooo....",
  "...yoooo....",
  "..yowkowk...",
  ".yooooooo...",
  "oooooooooOO.",
  "....ooooOO..",
  "...oooOO....",
  "...ooOO.....",
  "..ooO.......",
  "..oO........",
];

export const ART = {
  campaign: [
    "...........",
    "..kkk......",
    ".k...k..o..",
    ".k...k.o.o.",
    "..k.k...o.o",
    "..k.k....o.",
    ".kk.kk.....",
    ".kkkkk..o..",
    "........o..",
    "...........",
  ],
  sheet: [
    "kkkkkkkkk..",
    "kgegggggk..",
    "kkkkkkkkk..",
    "kg.g..g.k..",
    "kkkkkkkkk..",
    "kg.g..g.k..",
    "kkkkkkkkkoo",
    "kg.g..g.koo",
    "kkkkkkkkk..",
    "...........",
  ],
  review: [
    "...........",
    ".........o.",
    "........oo.",
    "....k..o...",
    "...kk.o....",
    "..k.kk.....",
    ".k...k.....",
    "k..........",
    "kkkkkkkkkkk",
    "...........",
  ],
  boost: [
    "...........",
    "..ooo......",
    ".o...o.k...",
    ".o.k.o.kk..",
    ".o...o.k.k.",
    "..ooo..k...",
    "...........",
    ".kk..kk..kk",
    ".kk..kk..kk",
    "...........",
  ],
};
