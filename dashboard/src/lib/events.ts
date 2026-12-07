/**
 * Live events from the API's WebSocket (`/ws/events`).
 *
 * Each message is one event envelope, exactly as it is on the Redis bus. The
 * payload schemas are in docs/events/*.json; the types below cover the events
 * the dashboard shows, and a test checks their fields against those schemas.
 */

export type Envelope<T = unknown> = {
  id: string;
  type: string;
  ts: string;
  source: string;
  mode: string;
  correlation_id: string;
  payload: T;
};

export type FillEvent = {
  fill_id: string;
  client_order_id: string;
  exchange_order_id: string;
  market_ticker: string;
  side: "yes" | "no";
  action: "buy" | "sell";
  price: string;
  count: string;
  fee: string;
  is_taker: boolean;
  exchange_ts: string;
};

export type OrderEvent = {
  client_order_id: string;
  exchange_order_id: string | null;
  intent_id: string;
  market_ticker: string;
  side: "yes" | "no";
  action: "buy" | "sell";
  limit_price: string;
  count: string;
  filled_count: string;
  remaining_count: string;
  status: string;
  reason: string | null;
  exchange_ts: string | null;
};

export type DecisionEvent = {
  decision_id: string;
  strategy: string;
  market_ticker: string;
  outcome: "trade" | "skip";
  reason: string;
  prediction_id: string | null;
  intent_id: string | null;
  model_probability: string | null;
  price: string | null;
  fee: string | null;
  edge: string | null;
};

export type PositionEvent = {
  market_ticker: string;
  position: string;
  average_price: string | null;
  cost_basis: string;
  realized_pnl: string;
  fees_paid: string;
  as_of: string;
};

export type AlertEvent = {
  severity: "info" | "warning" | "critical";
  title: string;
  message: string;
  dedupe_key: string | null;
};

/** Field names of each payload type above, keyed by its docs/events schema file. */
export const EVENT_FIELDS = {
  Fill: [
    "fill_id", "client_order_id", "exchange_order_id", "market_ticker", "side", "action",
    "price", "count", "fee", "is_taker", "exchange_ts",
  ],
  OrderUpdate: [
    "client_order_id", "exchange_order_id", "intent_id", "market_ticker", "side", "action",
    "limit_price", "count", "filled_count", "remaining_count", "status", "reason", "exchange_ts",
  ],
  Decision: [
    "decision_id", "strategy", "market_ticker", "outcome", "reason", "prediction_id",
    "intent_id", "model_probability", "price", "fee", "edge",
  ],
  Position: [
    "market_ticker", "position", "average_price", "cost_basis", "realized_pnl", "fees_paid",
    "as_of",
  ],
  Alert: ["severity", "title", "message", "dedupe_key"],
} as const satisfies Record<string, readonly string[]>;

/** Streams the live page listens to (not raw market data, which is high volume). */
export const LIVE_STREAMS = [
  "exec.fills",
  "exec.orders",
  "strat.decisions",
  "portfolio.positions",
  "sys.alerts",
] as const;

/**
 * The WebSocket URL. The socket goes straight to the API (Next.js rewrites don't
 * carry WebSockets); the session cookie is for the same host, so it is sent along.
 * Override the port with NEXT_PUBLIC_API_PORT, or the whole URL with NEXT_PUBLIC_API_WS_URL.
 */
export function eventsUrl(
  location: { protocol: string; hostname: string },
  streams: readonly string[] = LIVE_STREAMS,
  env: { url?: string; port?: string } = {
    url: process.env.NEXT_PUBLIC_API_WS_URL,
    port: process.env.NEXT_PUBLIC_API_PORT,
  },
): string {
  const base =
    env.url ||
    `${location.protocol === "https:" ? "wss" : "ws"}://${location.hostname}:${env.port || "8000"}/ws/events`;
  const query = streams.map((s) => `stream=${encodeURIComponent(s)}`).join("&");
  return query ? `${base}?${query}` : base;
}

/** Parses one socket message; null if it isn't an envelope. */
export function parseEnvelope(data: unknown): Envelope | null {
  if (typeof data !== "string") return null;
  try {
    const value = JSON.parse(data) as Partial<Envelope>;
    if (typeof value.type === "string" && typeof value.id === "string" && value.payload) {
      return value as Envelope;
    }
  } catch {
    // ignore malformed messages
  }
  return null;
}
