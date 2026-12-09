"use client";

import { Button } from "@/components/ui";

/** Shown instead of a blank page if something on a page fails to render. */
export default function PageError({ error, reset }: { error: Error; reset: () => void }) {
  return (
    <main className="mx-auto max-w-lg space-y-4 p-8">
      <h1 className="text-lg font-semibold">Something went wrong on this page</h1>
      <p className="rounded border border-loss/40 bg-loss/10 p-3 font-mono text-sm text-loss">
        {error.message}
      </p>
      <Button onClick={reset}>Try again</Button>
    </main>
  );
}
