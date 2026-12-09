"use client";

import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";

import { type BotState, type TradingMode, api } from "@/lib/api";
import { formatTime } from "@/lib/format";

import { Badge, Button, ErrorNote } from "./ui";

/**
 * The kill switch for one mode. Stopping is one click (after a confirm), with an
 * optional reason. Turning trading back on needs a written reason.
 */
export function KillSwitch({ state }: { state: BotState }) {
  const queryClient = useQueryClient();
  const [reason, setReason] = useState("");
  const [confirming, setConfirming] = useState(false);
  const mode = state.mode as TradingMode;

  const mutation = useMutation({
    mutationFn: () =>
      state.trading_enabled
        ? api.tripKillSwitch(mode, reason.trim() || undefined)
        : api.resumeTrading(mode, reason.trim()),
    onSuccess: async () => {
      setReason("");
      setConfirming(false);
      await queryClient.invalidateQueries();
    },
  });

  const stopping = state.trading_enabled;
  const reasonOk = stopping || reason.trim().length >= 3;

  return (
    <div className="space-y-3">
      <div className="flex items-center justify-between gap-2">
        <span className="font-semibold uppercase">{state.mode}</span>
        <Badge colour={state.trading_enabled ? "green" : "red"}>
          {state.trading_enabled ? "Trading on" : "Trading off"}
        </Badge>
      </div>
      {!state.trading_enabled && state.reason && (
        <p className="text-xs text-muted">
          Off because: {state.reason}
          {state.tripped_at ? ` (${formatTime(state.tripped_at)})` : ""}
        </p>
      )}
      <input
        value={reason}
        onChange={(e) => setReason(e.target.value)}
        placeholder={stopping ? "Reason (optional)" : "Why is it safe to trade again?"}
        maxLength={500}
        className="w-full rounded-lg border border-edge bg-surface px-3 py-1.5 text-sm outline-none focus:border-accent"
      />
      {confirming ? (
        <div className="flex gap-2">
          <Button
            variant={stopping ? "danger" : "default"}
            disabled={mutation.isPending || !reasonOk}
            onClick={() => mutation.mutate()}
          >
            {stopping ? "Yes, stop trading" : "Yes, turn trading on"}
          </Button>
          <Button variant="ghost" onClick={() => setConfirming(false)}>
            Cancel
          </Button>
        </div>
      ) : (
        <Button
          variant={stopping ? "danger" : "ghost"}
          disabled={!reasonOk}
          onClick={() => setConfirming(true)}
        >
          {stopping ? "Stop trading" : "Turn trading on"}
        </Button>
      )}
      <ErrorNote error={mutation.error} />
    </div>
  );
}
