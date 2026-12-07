"use client";

import {
  Area,
  AreaChart,
  CartesianGrid,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";

import type { DailyPnl } from "@/lib/api";
import { formatMoney, toChartNumber } from "@/lib/format";

import { Empty } from "./ui";

/** Ending equity per day. Tooltips show the exact strings; numbers only place the line. */
export function EquityChart({ days }: { days: DailyPnl[] }) {
  if (!days.length) {
    return <Empty>No daily P&amp;L yet. The line appears after the first day of paper trading.</Empty>;
  }
  const data = days.map((d) => ({
    day: d.day,
    equity: toChartNumber(d.ending_equity),
    label: formatMoney(d.ending_equity),
  }));
  return (
    <div className="h-64">
      <ResponsiveContainer width="100%" height="100%">
        <AreaChart data={data} margin={{ top: 8, right: 8, bottom: 0, left: 8 }}>
          <defs>
            <linearGradient id="equity" x1="0" y1="0" x2="0" y2="1">
              <stop offset="0%" stopColor="#60a5fa" stopOpacity={0.35} />
              <stop offset="100%" stopColor="#60a5fa" stopOpacity={0} />
            </linearGradient>
          </defs>
          <CartesianGrid stroke="#263040" vertical={false} />
          <XAxis dataKey="day" stroke="#8b97a8" fontSize={12} tickLine={false} />
          <YAxis
            stroke="#8b97a8"
            fontSize={12}
            tickLine={false}
            width={64}
            domain={["auto", "auto"]}
            tickFormatter={(v: number) => `$${v}`}
          />
          <Tooltip
            contentStyle={{ background: "#171c25", border: "1px solid #263040", borderRadius: 8 }}
            formatter={(_value, _name, item) => [String(item.payload.label), "Equity"]}
          />
          <Area type="monotone" dataKey="equity" stroke="#60a5fa" strokeWidth={2} fill="url(#equity)" />
        </AreaChart>
      </ResponsiveContainer>
    </div>
  );
}
