"use client";

import { useQuery } from "@tanstack/react-query";

import { KillSwitch } from "@/components/kill-switch";
import { Shell } from "@/components/shell";
import { Card, Empty, ErrorNote, Table, Td } from "@/components/ui";
import { api } from "@/lib/api";
import { formatMoney, formatPrice, formatTime } from "@/lib/format";

function percent(fraction: string): string {
  return formatPrice(fraction).replace("¢", "%");
}

function Settings() {
  const bots = useQuery({ queryKey: ["bot-state"], queryFn: api.botState });
  const settings = useQuery({ queryKey: ["settings"], queryFn: api.settings });
  const audit = useQuery({ queryKey: ["audit-log"], queryFn: () => api.auditLog({ limit: 50 }) });
  const s = settings.data;
  const r = s?.risk;

  const rows: [string, string][] = r
    ? [
        ["Max cost of one order", formatMoney(r.max_order_cost)],
        ["Max exposure in one market", formatMoney(r.max_market_exposure)],
        ["Max exposure in one event", formatMoney(r.max_event_exposure)],
        ["Max exposure in one category", `${percent(r.max_category_exposure)} of bankroll`],
        ["Max total exposure", `${percent(r.max_total_exposure)} of bankroll`],
        ["Daily loss that stops trading", `${percent(r.max_daily_loss)} of bankroll`],
        ["Drawdown that stops trading", `${percent(r.max_drawdown)} from peak`],
        ["Max orders per minute", String(r.max_orders_per_minute)],
        ["Minimum edge per contract", formatMoney(r.min_edge)],
        ["Extra edge below", `${formatPrice(r.low_price_threshold)}: +${formatMoney(r.low_price_extra_margin)}`],
        ["Order book too old after", `${r.max_book_age_seconds} s`],
        ["Kelly fraction", r.kelly_fraction],
      ]
    : [];

  return (
    <>
      <Card title="Kill switch">
        <ErrorNote error={bots.error} />
        <div className="grid gap-6 md:grid-cols-3">
          {bots.data?.map((state) => (
            <div key={state.mode} className="rounded-lg border border-edge p-4">
              <KillSwitch state={state} />
            </div>
          ))}
        </div>
      </Card>

      <div className="grid gap-6 lg:grid-cols-2">
        <Card title="Configuration (read only)">
          <ErrorNote error={settings.error} />
          {s && (
            <div className="space-y-1 text-sm">
              <p>
                Mode <b>{s.mode}</b> · Kalshi <b>{s.kalshi_env}</b> · LLM budget{" "}
                <b>{formatMoney(s.llm_daily_budget_usd)}/day</b>
              </p>
              <Table head={["Risk limit", "Value"]}>
                {rows.map(([label, value]) => (
                  <tr key={label}>
                    <Td className="text-muted">{label}</Td>
                    <Td>{value}</Td>
                  </tr>
                ))}
              </Table>
              <p className="pt-2 text-xs text-muted">
                Change these with RISK_* settings in .env, then restart the services.
              </p>
            </div>
          )}
        </Card>

        <Card title="Audit log">
          {audit.data?.length ? (
            <Table head={["Time", "Action", "Mode", "Reason"]}>
              {audit.data.map((a) => (
                <tr key={a.id}>
                  <Td className="text-muted">{formatTime(a.ts)}</Td>
                  <Td>{a.action}</Td>
                  <Td>{a.mode ?? ""}</Td>
                  <Td className="max-w-xs truncate text-muted">{String(a.details.reason ?? "")}</Td>
                </tr>
              ))}
            </Table>
          ) : (
            <Empty>No control actions yet.</Empty>
          )}
        </Card>
      </div>
    </>
  );
}

export default function Page() {
  return (
    <Shell>
      <Settings />
    </Shell>
  );
}
