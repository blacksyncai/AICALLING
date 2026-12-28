type Line = { id: string; who: "you" | "agent"; text: string; final: boolean };

// LiveKit sends a new snapshot stream per caller update, but streams agent text as deltas.
export function transcriptUpdate(lines: Line[], update: Line): Line[] {
  const index = lines.findIndex(l => l.id === update.id && l.who === update.who);
  if (index === -1) return [...lines, update];
  if (lines[index].final) return lines;
  return lines.map((line, i) => i === index ? update : line);
}
