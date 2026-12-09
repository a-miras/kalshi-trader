"use client";

import { useInfiniteQuery } from "@tanstack/react-query";
import { useState } from "react";

import { Shell } from "@/components/shell";
import { DecisionsTable, FillsTable, OrdersTable, SettlementsTable } from "@/components/tables";
import { Button, Card, ErrorNote } from "@/components/ui";
import { type Decision, type Fill, type Order, type Settlement, api } from "@/lib/api";

const PAGE = 50;

/** A newest-first list that pages backwards with `before`. */
function usePaged<T>(key: string, fetchPage: (before?: string) => Promise<T[]>, timeOf: (row: T) => string) {
  return useInfiniteQuery({
    queryKey: [key, "history"],
    queryFn: ({ pageParam }) => fetchPage(pageParam),
    initialPageParam: undefined as string | undefined,
    getNextPageParam: (last) => {
      const oldest = last.at(-1);
      return last.length === PAGE && oldest ? timeOf(oldest) : undefined;
    },
  });
}

const TABS = ["Trades", "Orders", "Decisions", "Settlements"] as const;
type Tab = (typeof TABS)[number];

function History() {
  const [tab, setTab] = useState<Tab>("Trades");
  const fills = usePaged<Fill>("fills", (before) => api.fills({ limit: PAGE, before }), (f) => f.exchange_ts);
  const orders = usePaged<Order>("orders", (before) => api.orders({ limit: PAGE, before }), (o) => o.created_at);
  const decisions = usePaged<Decision>(
    "decisions",
    (before) => api.decisions({ limit: PAGE, before }),
    (d) => d.decided_at,
  );
  const settlements = usePaged<Settlement>(
    "settlements",
    (before) => api.settlements({ limit: PAGE, before }),
    (s) => s.settled_at,
  );

  const current = { Trades: fills, Orders: orders, Decisions: decisions, Settlements: settlements }[tab];

  return (
    <Card
      action={
        <div className="flex gap-1">
          {TABS.map((t) => (
            <button
              key={t}
              onClick={() => setTab(t)}
              className={`rounded-md px-3 py-1 text-sm ${t === tab ? "bg-edge text-white" : "text-muted hover:text-white"}`}
            >
              {t}
            </button>
          ))}
        </div>
      }
      title="History"
    >
      <ErrorNote error={current.error} />
      {tab === "Trades" && <FillsTable fills={fills.data?.pages.flat() ?? []} />}
      {tab === "Orders" && <OrdersTable orders={orders.data?.pages.flat() ?? []} />}
      {tab === "Decisions" && <DecisionsTable decisions={decisions.data?.pages.flat() ?? []} />}
      {tab === "Settlements" && <SettlementsTable settlements={settlements.data?.pages.flat() ?? []} />}
      {current.hasNextPage && (
        <div className="mt-4 text-center">
          <Button variant="ghost" disabled={current.isFetchingNextPage} onClick={() => void current.fetchNextPage()}>
            {current.isFetchingNextPage ? "Loading…" : "Load older"}
          </Button>
        </div>
      )}
    </Card>
  );
}

export default function Page() {
  return (
    <Shell>
      <History />
    </Shell>
  );
}
