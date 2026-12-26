"use client";

import { useSession } from "@/lib/session";
import { Sparky } from "./Sparky";

/** Sparky rolls out by account (admin switch). Accounts without it see a short note instead. */
export function SparkyGate() {
  const { session } = useSession();
  if (!session) return null;
  if (!session.user.is_superadmin && !session.features?.sparky) {
    return (
      <div className="mx-auto mt-24 max-w-md rounded-xl border border-zinc-200 bg-white p-6 text-center dark:border-zinc-800 dark:bg-zinc-900">
        <h1 className="text-lg font-semibold">Sparky is coming soon</h1>
        <p className="mt-2 text-sm text-zinc-500">We&apos;re finishing Sparky now. It will show up here when it&apos;s ready.</p>
      </div>
    );
  }
  return <Sparky />;
}
