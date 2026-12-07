/** Tables for trades, orders, decisions and positions. */

import type { Decision, Fill, Order, Position, Settlement } from "@/lib/api";
import {
  contractCost,
  formatCount,
  formatMoney,
  formatPrice,
  formatProbability,
  formatTime,
} from "@/lib/format";

import { Badge, Empty, Money, Table, Td } from "./ui";

function Side({ side, action }: { side: string; action: string }) {
  return (
    <Badge colour={action === "buy" ? "green" : "amber"}>
      {action} {side.toUpperCase()}
    </Badge>
  );
}

export function FillsTable({ fills, empty }: { fills: Fill[]; empty?: string }) {
  if (!fills.length) return <Empty>{empty ?? "No trades yet."}</Empty>;
  return (
    <Table head={["Time", "Market", "Trade", "Contracts", "Price", "Cost", "Fee", "Type"]}>
      {fills.map((f) => (
        <tr key={f.fill_id}>
          <Td className="text-muted">{formatTime(f.exchange_ts)}</Td>
          <Td className="font-mono text-xs">{f.market_ticker}</Td>
          <Td>
            <Side side={f.side} action={f.action} />
          </Td>
          <Td>{formatCount(f.count)}</Td>
          <Td>{formatPrice(f.price)}</Td>
          <Td>{formatMoney(contractCost(f.price, f.count))}</Td>
          <Td className="text-muted">{formatMoney(f.fee)}</Td>
          <Td className="text-muted">{f.is_taker ? "taker" : "maker"}</Td>
        </tr>
      ))}
    </Table>
  );
}

export function OrdersTable({ orders }: { orders: Order[] }) {
  if (!orders.length) return <Empty>No orders yet.</Empty>;
  const colour = (status: string) =>
    status === "executed" ? "green" : status === "resting" || status === "submitted" ? "blue" : "grey";
  return (
    <Table head={["Created", "Market", "Order", "Limit", "Filled", "Status", "Reason"]}>
      {orders.map((o) => (
        <tr key={o.client_order_id}>
          <Td className="text-muted">{formatTime(o.created_at)}</Td>
          <Td className="font-mono text-xs">{o.market_ticker}</Td>
          <Td>
            <Side side={o.side} action={o.action} />
          </Td>
          <Td>{formatPrice(o.limit_price)}</Td>
          <Td>
            {formatCount(o.filled_count)} / {formatCount(o.count)}
          </Td>
          <Td>
            <Badge colour={colour(o.status)}>{o.status}</Badge>
          </Td>
          <Td className="text-muted">{o.reason ?? ""}</Td>
        </tr>
      ))}
    </Table>
  );
}

export function DecisionsTable({ decisions }: { decisions: Decision[] }) {
  if (!decisions.length) return <Empty>No decisions yet. The strategy hasn&apos;t run.</Empty>;
  return (
    <Table head={["Time", "Market", "Decision", "Model", "Price", "Edge", "Risk", "Why"]}>
      {decisions.map((d) => (
        <tr key={d.decision_id}>
          <Td className="text-muted">{formatTime(d.decided_at)}</Td>
          <Td className="font-mono text-xs">{d.market_ticker}</Td>
          <Td>
            <Badge colour={d.outcome === "trade" ? "green" : "grey"}>{d.outcome}</Badge>
          </Td>
          <Td>{formatProbability(d.model_probability)}</Td>
          <Td>{formatPrice(d.price)}</Td>
          <Td>{d.edge ? <Money value={d.edge} /> : "–"}</Td>
          <Td>
            {d.risk_verdict ? (
              <Badge colour={d.risk_verdict === "approved" ? "green" : "red"}>{d.risk_verdict}</Badge>
            ) : (
              ""
            )}
          </Td>
          <Td className="max-w-xs truncate text-muted">{d.reason}</Td>
        </tr>
      ))}
    </Table>
  );
}

export function PositionsTable({ positions }: { positions: Position[] }) {
  if (!positions.length) return <Empty>No open positions.</Empty>;
  return (
    <Table head={["Market", "Holding", "Avg price", "Cost", "Realized P&L", "Fees", "Updated"]}>
      {positions.map((p) => {
        const count = p.position.startsWith("-") ? p.position.slice(1) : p.position;
        return (
          <tr key={p.market_ticker}>
            <Td className="font-mono text-xs">{p.market_ticker}</Td>
            <Td>
              {formatCount(count)} {p.position.startsWith("-") ? "NO" : "YES"}
            </Td>
            <Td>{formatPrice(p.average_price)}</Td>
            <Td>{formatMoney(p.cost_basis)}</Td>
            <Td>
              <Money value={p.realized_pnl} />
            </Td>
            <Td className="text-muted">{formatMoney(p.fees_paid)}</Td>
            <Td className="text-muted">{formatTime(p.as_of)}</Td>
          </tr>
        );
      })}
    </Table>
  );
}

export function SettlementsTable({ settlements }: { settlements: Settlement[] }) {
  if (!settlements.length) return <Empty>No settled markets yet.</Empty>;
  return (
    <Table head={["Settled", "Market", "Result", "Held", "Payout", "Fees", "P&L"]}>
      {settlements.map((s) => (
        <tr key={s.market_ticker}>
          <Td className="text-muted">{formatTime(s.settled_at)}</Td>
          <Td className="font-mono text-xs">{s.market_ticker}</Td>
          <Td>
            <Badge colour="blue">{s.result.toUpperCase()}</Badge>
          </Td>
          <Td>
            {formatCount(s.yes_count)} YES / {formatCount(s.no_count)} NO
          </Td>
          <Td>{formatMoney(s.revenue)}</Td>
          <Td className="text-muted">{formatMoney(s.fees)}</Td>
          <Td>
            <Money value={s.realized_pnl} />
          </Td>
        </tr>
      ))}
    </Table>
  );
}
