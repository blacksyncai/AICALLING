"use client";

import { useEffect } from "react";

// A page crashed in the browser. Most often it's an open tab still running the previous version after a deploy
// (its code files are gone), so reload once to pick up the new version; otherwise offer a reload instead of a blank screen.
const STALE = /ChunkLoadError|Loading (CSS )?chunk|dynamically imported module|Importing a module script failed/i;

export default function AppError({ error, reset }: { error: Error & { digest?: string }; reset: () => void }) {
  const stale = STALE.test(`${error?.name} ${error?.message}`);
  useEffect(() => {
    console.error(error);
    if (!stale) return;
    try {
      if (sessionStorage.getItem("bs-reloaded") === location.pathname) return;
      sessionStorage.setItem("bs-reloaded", location.pathname);
    } catch { /* storage off: still reload once */ }
    location.reload();
  }, [error, stale]);

  return (
    <div className="flex min-h-[60vh] items-center justify-center p-6">
      <div className="max-w-md rounded-2xl border border-zinc-200 bg-white p-6 text-center shadow-sm">
        <h2 className="font-display text-lg font-semibold text-zinc-900">{stale ? "Updating BlackSync…" : "This page hit a snag"}</h2>
        <p className="mt-1.5 text-sm text-zinc-600">
          {stale ? "A new version was just released. Reloading." : "Something went wrong loading this page. Your data is safe."}
        </p>
        {!stale && error?.message && <p className="mt-3 rounded-lg bg-zinc-50 px-3 py-2 text-left font-mono text-xs text-zinc-500 [overflow-wrap:anywhere]">{error.message}</p>}
        <div className="mt-4 flex justify-center gap-2">
          <button onClick={() => reset()} className="rounded-lg border border-zinc-200 px-4 py-2 text-sm font-medium text-zinc-800 hover:bg-zinc-50">Try again</button>
          <button onClick={() => location.reload()} className="rounded-lg bg-zinc-900 px-4 py-2 text-sm font-medium text-white hover:bg-zinc-800">Reload page</button>
        </div>
      </div>
    </div>
  );
}
