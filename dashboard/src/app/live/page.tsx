"use client";

import { useQuery } from "@tanstack/react-query";

import { Shell } from "@/components/shell";
import { DecisionsTable, FillsTable } from "@/components/tables";
import { Badge, Card, Empty } from "@/components/ui";
import { api } from "@/lib/api";
import type {
  AlertEvent,
  DecisionEvent,
  Envelope,
  FillEvent,
  OrderEvent,
  PositionEvent,
} from "@/lib/events";
import {
  formatCount,
  formatMoney,
  formatPrice,
  formatProbability,
  formatTime,
} from "@/lib/format";
import { type Connection, useLiveEvents } from "@/lib/use-live-events";

/** One line of plain English per event. */
function describe(event: Envelope): { tag: string; colour: "green" | "red" | "blue" | "grey" | "amber"; text: string } {
  if (event.type === "fill") {
    const f = event.payload as FillEvent;
    return {
      tag: "trade",
      colour: "green",
      text: `${f.action === "buy" ? "Bought" : "Sold"} ${formatCount(f.count)} ${f.side.toUpperCase()} of ${f.market_ticker} at ${formatPrice(f.price)} (fee ${formatMoney(f.fee)})`,
    };
  }
  if (event.type.startsWith("order.")) {
    const o = event.payload as OrderEvent;
    return {
      tag: `order ${o.status}`,
      colour: o.status === "rejected" ? "red" : "blue",
      text: `${o.action} ${formatCount(o.count)} ${o.side.toUpperCase()} of ${o.market_ticker} at ${formatPrice(o.limit_price)}, filled ${formatCount(o.filled_count)}${o.reason ? ` (${o.reason})` : ""}`,
    };
  }
  if (event.type === "decision") {
    const d = event.payload as DecisionEvent;
    return {
      tag: d.outcome,
      colour: d.outcome === "trade" ? "green" : "grey",
      text: `${d.market_ticker}: model ${formatProbability(d.model_probability)} vs price ${formatPrice(d.price)}. ${d.reason}`,
    };
  }
  if (event.type === "position") {
    const p = event.payload as PositionEvent;
    return {
      tag: "position",
      colour: "blue",
      text: `${p.market_ticker}: now holding ${formatCount(p.position)}, realized ${formatMoney(p.realized_pnl, { signed: true })}`,
    };
  }
  if (event.type === "alert") {
    const a = event.payload as AlertEvent;
    return {
      tag: a.severity,
      colour: a.severity === "critical" ? "red" : a.severity === "warning" ? "amber" : "grey",
      text: `${a.title}: ${a.message}`,
    };
  }
  return { tag: event.type, colour: "grey", text: "" };
}

function ConnectionBadge({ connection }: { connection: Connection }) {
  const label = { open: "Live", connecting: "Connecting…", closed: "Reconnecting…" }[connection];
  return <Badge colour={connection === "open" ? "green" : "amber"}>{label}</Badge>;
}

function Live() {
  const { events, connection } = useLiveEvents();
  const fills = useQuery({ queryKey: ["fills", "live"], queryFn: () => api.fills({ limit: 25 }) });
  const decisions = useQuery({
    queryKey: ["decisions", "live"],
    queryFn: () => api.decisions({ limit: 25 }),
  });

  return (
    <>
      <Card title="Live feed" action={<ConnectionBadge connection={connection} />}>
        {events.length ? (
          <ul className="divide-y divide-edge">
            {events.map((e) => {
              const line = describe(e);
              return (
                <li key={e.id} className="flex items-start gap-3 py-2 text-sm">
                  <span className="w-20 shrink-0 text-muted">{formatTime(e.ts).split(", ")[1]}</span>
                  <span className="w-28 shrink-0">
                    <Badge colour={line.colour}>{line.tag}</Badge>
                  </span>
                  <span>{line.text}</span>
                </li>
              );
            })}
          </ul>
        ) : (
          <Empty>
            Waiting for events. Trades, orders, decisions and alerts show up here the moment they
            happen.
          </Empty>
        )}
      </Card>
      <Card title="Recent trades">
        <FillsTable fills={fills.data ?? []} />
      </Card>
      <Card title="Recent decisions (including skips)">
        <DecisionsTable decisions={decisions.data ?? []} />
      </Card>
    </>
  );
}

export default function Page() {
  return (
    <Shell>
      <Live />
    </Shell>
  );
}
