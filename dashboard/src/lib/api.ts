/**
 * Typed calls to the API backend.
 *
 * Types come from `api-types.ts`, generated from docs/api/openapi.json
 * (`npm run types`). The browser calls `/api/...` on the dashboard's own origin;
 * Next.js forwards it to the API (next.config.ts), so the session cookie is
 * first-party and HttpOnly.
 */

import type { components, operations, paths } from "./api-types";

export type Schemas = components["schemas"];
export type Overview = Schemas["Overview"];
export type Status = Schemas["StatusOut"];
export type Fill = Schemas["FillOut"];
export type Order = Schemas["OrderOut"];
export type Decision = Schemas["DecisionOut"];
export type Position = Schemas["PositionOut"];
export type Settlement = Schemas["SettlementOut"];
export type DailyPnl = Schemas["DailyPnl"];
export type BotState = Schemas["BotState"];
export type Settings = Schemas["SettingsOut"];
export type AuditEntry = Schemas["AuditEntry"];
export type Session = Schemas["SessionOut"];
export type TradingMode = Schemas["KillSwitchRequest"]["mode"];

type Query<Op extends keyof operations> = operations[Op] extends {
  parameters: { query?: infer Q };
}
  ? NonNullable<Q>
  : never;

/** Thrown for any non-2xx response. `status` 401 means "log in again". */
export class ApiError extends Error {
  constructor(
    readonly status: number,
    message: string,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

export const API_BASE = "/api";

/** Builds a query string; arrays repeat the key (`status=a&status=b`). */
export function queryString(params: Record<string, unknown> | undefined): string {
  if (!params) return "";
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value === undefined || value === null || value === "") continue;
    for (const item of Array.isArray(value) ? value : [value]) search.append(key, String(item));
  }
  const text = search.toString();
  return text ? `?${text}` : "";
}

async function request<T>(method: "GET" | "POST", path: keyof paths, init: {
  query?: Record<string, unknown>;
  body?: unknown;
  pathParams?: Record<string, string>;
} = {}): Promise<T> {
  let url = `${API_BASE}${path}`;
  for (const [name, value] of Object.entries(init.pathParams ?? {})) {
    url = url.replace(`{${name}}`, encodeURIComponent(value));
  }
  const response = await fetch(url + queryString(init.query), {
    method,
    credentials: "same-origin",
    headers: init.body === undefined ? undefined : { "content-type": "application/json" },
    body: init.body === undefined ? undefined : JSON.stringify(init.body),
    cache: "no-store",
  });
  if (!response.ok) {
    let detail = response.statusText;
    try {
      const data = (await response.json()) as { detail?: unknown };
      if (typeof data.detail === "string") detail = data.detail;
      else if (data.detail) detail = JSON.stringify(data.detail);
    } catch {
      // not JSON; keep the status text
    }
    throw new ApiError(response.status, detail);
  }
  return (await response.json()) as T;
}

export const api = {
  session: () => request<Session>("GET", "/auth/session"),
  login: (password: string) => request<Session>("POST", "/auth/login", { body: { password } }),
  logout: () => request<Session>("POST", "/auth/logout"),

  overview: (query?: Query<"overview">) => request<Overview>("GET", "/overview", { query }),
  status: () => request<Status>("GET", "/status"),
  fills: (query?: Query<"list_fills">) => request<Fill[]>("GET", "/fills", { query }),
  orders: (query?: Query<"list_orders">) => request<Order[]>("GET", "/orders", { query }),
  decisions: (query?: Query<"list_decisions">) =>
    request<Decision[]>("GET", "/decisions", { query }),
  positions: (query?: Query<"list_positions">) =>
    request<Position[]>("GET", "/positions", { query }),
  settlements: (query?: Query<"list_settlements">) =>
    request<Settlement[]>("GET", "/settlements", { query }),
  dailyPnl: (query?: Query<"list_daily_pnl">) =>
    request<DailyPnl[]>("GET", "/pnl/daily", { query }),

  botState: () => request<BotState[]>("GET", "/bot-state"),
  settings: () => request<Settings>("GET", "/settings"),
  auditLog: (query?: Query<"list_audit_log">) =>
    request<AuditEntry[]>("GET", "/audit-log", { query }),
  tripKillSwitch: (mode: TradingMode, reason?: string) =>
    request<BotState>("POST", "/kill-switch", { body: reason ? { mode, reason } : { mode } }),
  resumeTrading: (mode: TradingMode, reason: string) =>
    request<BotState>("POST", "/kill-switch/resume", { body: { mode, reason, confirm: true } }),
};
