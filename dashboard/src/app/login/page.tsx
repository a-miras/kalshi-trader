"use client";

import { useQueryClient } from "@tanstack/react-query";
import { useRouter } from "next/navigation";
import { useState } from "react";

import { Button, ErrorNote } from "@/components/ui";
import { api } from "@/lib/api";

export default function LoginPage() {
  const router = useRouter();
  const queryClient = useQueryClient();
  const [password, setPassword] = useState("");
  const [error, setError] = useState<unknown>(null);
  const [busy, setBusy] = useState(false);

  const submit = async (event: React.FormEvent) => {
    event.preventDefault();
    setBusy(true);
    setError(null);
    try {
      const session = await api.login(password);
      // Drop anything cached while logged out, and record the new session so the
      // pages don't bounce back here on the old "not logged in" answer.
      queryClient.clear();
      queryClient.setQueryData(["session"], session);
      router.replace("/");
    } catch (e) {
      setError(e);
      setBusy(false);
    }
  };

  return (
    <main className="flex min-h-screen items-center justify-center p-4">
      <form
        onSubmit={(e) => void submit(e)}
        className="w-full max-w-sm space-y-4 rounded-xl border border-edge bg-panel p-6"
      >
        <h1 className="text-lg font-semibold">kalshi-trader</h1>
        <label className="block space-y-1">
          <span className="text-sm text-muted">Password</span>
          <input
            type="password"
            autoFocus
            autoComplete="current-password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            className="w-full rounded-lg border border-edge bg-surface px-3 py-2 outline-none focus:border-accent"
          />
        </label>
        <ErrorNote error={error} />
        <Button type="submit" disabled={busy || !password} className="w-full">
          {busy ? "Logging in…" : "Log in"}
        </Button>
        <p className="text-xs text-muted">The password is API_PASSWORD in your .env file.</p>
      </form>
    </main>
  );
}
