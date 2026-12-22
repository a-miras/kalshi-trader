"use client";

import { useQuery } from "@tanstack/react-query";
import Link from "next/link";

import { EquityChart } from "@/components/equity-chart";
import { KillSwitch } from "@/components/kill-switch";
import { Shell } from "@/components/shell";
import { FillsTable, PositionsTable } from "@/components/tables";
import { Badge, Card, ErrorNote, Stat } from "@/components/ui";
import { api } from "@/lib/api";
import { subtractMoney, formatMoney, timeAgo } from "@/lib/format";

/** Older than this, a heartbeat or a data source counts as stale. */
const STALE_MS = 5 * 60_000;

function Freshness({
  label,
  at,
  now,
}: {
  label: string;
  at: string | null | undefined;
  now: Date;
}) {
  const fresh = !!at && now.getTime() - new Date(at).getTime() < STALE_MS;
  return (
    <div className="flex items-center justify-between text-sm">
      <span className="text-muted">{label}</span>
      <span className="flex items-center gap-2">
        {timeAgo(at, now)}
        <span className={`h-2 w-2 rounded-full ${fresh ? "bg-gain" : "bg-edge"}`} />
      </span>
    </div>
  );
}

function Overview() {
  const overview = useQuery({ queryKey: ["overview"], queryFn: () => api.overview() });
  const pnl = useQuery({ queryKey: ["pnl"], queryFn: () => api.dailyPnl() });
  const positions = useQuery({ queryKey: ["positions"], queryFn: () => api.positions() });
  const fills = useQuery({ queryKey: ["fills", "recent"], queryFn: () => api.fills({ limit: 10 }) });
  const status = useQuery({ queryKey: ["status"], queryFn: api.status });

  const o = overview.data;
  const latest = o?.latest_pnl;
  const today = latest ? subtractMoney(latest.ending_equity, latest.starting_equity) : null;
  // "How long ago" is measured against the API's clock, as of the last refresh.
  const now = new Date(status.data?.as_of ?? 0);

  return (
    <>
      <ErrorNote error={overview.error} />
      <div className="grid grid-cols-2 gap-4 lg:grid-cols-4">
        <Stat
          label="Equity"
          value={latest ? formatMoney(latest.ending_equity) : "–"}
          hint={latest ? `as of ${latest.day}` : "no P&L recorded yet"}
        />
        <Stat
          label="P&L today"
          value={today ? formatMoney(today, { signed: true }) : "–"}
          valueTone={today}
          hint={latest ? `after ${formatMoney(latest.fees)} fees` : undefined}
        />
        <Stat
          label="Realized P&L (all time)"
          value={o ? formatMoney(o.realized_pnl_total, { signed: true }) : "–"}
          valueTone={o?.realized_pnl_total ?? null}
          hint={o ? `fees ${formatMoney(o.fees_total)}` : undefined}
        />
        <Stat
          label="Today"
          value={o ? `${o.fills_today} fills` : "–"}
          hint={
            o
              ? `${o.trades_today} trades of ${o.decisions_today} decisions · ${o.open_orders} open orders`
              : undefined
          }
        />
      </div>

      <div className="grid gap-6 lg:grid-cols-3">
        <Card title="Equity curve" className="lg:col-span-2">
          <EquityChart days={pnl.data ?? []} />
        </Card>
        <div className="space-y-6">
          <Card title="Kill switch">{o ? <KillSwitch state={o.bot} /> : null}</Card>
          <Card title="System">
            <div className="space-y-2">
              <Freshness label="Order books" at={status.data?.last_book_snapshot} now={now} />
              <Freshness label="Public trades" at={status.data?.last_public_trade} now={now} />
              <Freshness label="Weather data" at={status.data?.last_signal} now={now} />
              <div className="flex items-center justify-between text-sm">
                <span className="text-muted">Open markets</span>
                <span>{status.data?.markets_open ?? "–"}</span>
              </div>
              {status.data?.heartbeats.map((h) => (
                <div key={`${h.service}/${h.instance}`} className="flex items-center justify-between text-sm">
                  <span className="text-muted">{h.service}</span>
                  <span className="flex items-center gap-2">
                    {timeAgo(h.last_seen, now)}
                    <Badge colour={h.status === "ok" ? "green" : "amber"}>{h.status}</Badge>
                  </span>
                </div>
              ))}
            </div>
          </Card>
        </div>
      </div>

      <Card title={`Open positions (${o?.open_positions ?? 0})`}>
        <PositionsTable positions={positions.data ?? []} />
      </Card>

      <Card
        title="Latest trades"
        action={
          <Link href="/live" className="text-sm text-accent">
            Watch live →
          </Link>
        }
      >
        <FillsTable
          fills={fills.data ?? []}
          empty="No paper trades yet. They appear here once the strategy, risk and execution services are running."
        />
      </Card>
    </>
  );
}

export default function Page() {
  return (
    <Shell>
      <Overview />
    </Shell>
  );
}
