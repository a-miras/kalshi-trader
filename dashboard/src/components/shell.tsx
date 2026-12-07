"use client";

import { useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { useEffect } from "react";

import { ApiError, api } from "@/lib/api";

import { Badge, Button } from "./ui";

const NAV = [
  { href: "/", label: "Overview" },
  { href: "/live", label: "Live trades" },
  { href: "/history", label: "History" },
  { href: "/settings", label: "Settings" },
];

/**
 * The page frame: checks the session (sending you to /login if needed), then
 * shows the navigation, the mode and whether trading is on.
 */
export function Shell({ children }: { children: React.ReactNode }) {
  const router = useRouter();
  const pathname = usePathname();
  const queryClient = useQueryClient();
  const session = useQuery({ queryKey: ["session"], queryFn: api.session, refetchInterval: 60_000 });
  const overview = useQuery({
    queryKey: ["overview"],
    queryFn: () => api.overview(),
    enabled: session.data?.authenticated === true,
  });

  const loggedOut =
    session.data?.authenticated === false ||
    (overview.error instanceof ApiError && overview.error.status === 401);

  useEffect(() => {
    if (loggedOut) router.replace("/login");
  }, [loggedOut, router]);

  if (!session.data?.authenticated || loggedOut) {
    return <p className="p-8 text-sm text-muted">{session.error ? "Can't reach the API." : "Loading…"}</p>;
  }

  const bot = overview.data?.bot;
  const logout = async () => {
    await api.logout();
    queryClient.clear();
    router.replace("/login");
  };

  return (
    <div className="mx-auto max-w-7xl px-4 pb-12">
      <header className="flex flex-wrap items-center gap-4 border-b border-edge py-3">
        <span className="font-semibold">kalshi-trader</span>
        <nav className="flex gap-1">
          {NAV.map((item) => (
            <Link
              key={item.href}
              href={item.href}
              className={`rounded-md px-3 py-1.5 text-sm ${
                pathname === item.href ? "bg-edge text-white" : "text-muted hover:text-white"
              }`}
            >
              {item.label}
            </Link>
          ))}
        </nav>
        <div className="ml-auto flex items-center gap-2">
          {overview.data && <Badge colour="blue">{overview.data.mode.toUpperCase()}</Badge>}
          {bot && (
            <Badge colour={bot.trading_enabled ? "green" : "red"}>
              {bot.trading_enabled ? "Trading on" : "Trading off"}
            </Badge>
          )}
          <Button variant="ghost" onClick={() => void logout()}>
            Log out
          </Button>
        </div>
      </header>
      <main className="mt-6 space-y-6">{children}</main>
    </div>
  );
}
