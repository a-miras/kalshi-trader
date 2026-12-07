"use client";

import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";

import { type Envelope, LIVE_STREAMS, eventsUrl, parseEnvelope } from "./events";

export type Connection = "connecting" | "open" | "closed";

const MAX_EVENTS = 200;
const RETRY_MS = [1_000, 2_000, 5_000, 10_000, 30_000];

/** Which cached queries an event makes stale, so pages refresh on their own. */
const REFRESH: Record<string, string[][]> = {
  "exec.fills": [["fills"], ["overview"], ["positions"]],
  "exec.orders": [["orders"], ["overview"]],
  "strat.decisions": [["decisions"], ["overview"]],
  "portfolio.positions": [["positions"], ["overview"], ["pnl"]],
  "sys.alerts": [["bot-state"], ["overview"], ["audit-log"]],
};

function streamOf(type: string): string | undefined {
  if (type === "fill") return "exec.fills";
  if (type.startsWith("order.")) return "exec.orders";
  if (type === "decision") return "strat.decisions";
  if (type === "position") return "portfolio.positions";
  if (type === "alert") return "sys.alerts";
  return undefined;
}

/**
 * Keeps a WebSocket to the API open while mounted, reconnecting with backoff.
 * Returns the newest events first (up to 200) and the connection state, and
 * refreshes the matching REST queries whenever an event arrives.
 */
export function useLiveEvents(): { events: Envelope[]; connection: Connection } {
  const queryClient = useQueryClient();
  const [events, setEvents] = useState<Envelope[]>([]);
  const [connection, setConnection] = useState<Connection>("connecting");
  const attempt = useRef(0);

  useEffect(() => {
    let socket: WebSocket | null = null;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let stopped = false;

    const connect = () => {
      setConnection("connecting");
      socket = new WebSocket(eventsUrl(window.location, LIVE_STREAMS));
      socket.onopen = () => {
        attempt.current = 0;
        setConnection("open");
      };
      socket.onmessage = (message: MessageEvent) => {
        const envelope = parseEnvelope(message.data);
        if (!envelope) return;
        setEvents((previous) => [envelope, ...previous].slice(0, MAX_EVENTS));
        const stream = streamOf(envelope.type);
        for (const key of (stream && REFRESH[stream]) || []) {
          void queryClient.invalidateQueries({ queryKey: key });
        }
      };
      socket.onclose = () => {
        setConnection("closed");
        if (stopped) return;
        const delay = RETRY_MS[Math.min(attempt.current, RETRY_MS.length - 1)];
        attempt.current += 1;
        timer = setTimeout(connect, delay);
      };
    };

    connect();
    return () => {
      stopped = true;
      clearTimeout(timer);
      socket?.close();
    };
  }, [queryClient]);

  return { events, connection };
}
