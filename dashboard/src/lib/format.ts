/**
 * Display helpers for exact decimal strings from the API.
 *
 * The API sends money, prices and counts as decimal strings ("12.3400") so no
 * precision is lost. These helpers format them with BigInt arithmetic on the
 * digits, never through a JavaScript float. Only charts convert to numbers
 * (see `toChartNumber`), because a chart's pixel position doesn't need to be exact.
 */

const DECIMAL = /^(-)?(\d+)(?:\.(\d+))?$/;

/** The value times 10^places as a BigInt, rounded half away from zero. */
export function toScaled(value: string, places: number): bigint {
  const match = DECIMAL.exec(value.trim());
  if (!match) throw new Error(`not a decimal string: ${JSON.stringify(value)}`);
  const [, minus, whole = "0", fraction = ""] = match;
  const padded = fraction.padEnd(places + 1, "0");
  let scaled = BigInt(whole + padded.slice(0, places));
  const nextDigit = Number(padded[places] ?? "0");
  if (nextDigit >= 5) scaled += 1n;
  return minus && scaled !== 0n ? -scaled : scaled;
}

function groupThousands(digits: string): string {
  return digits.replace(/\B(?=(\d{3})+(?!\d))/g, ",");
}

function splitScaled(
  scaled: bigint,
  places: number,
): { negative: boolean; whole: string; fraction: string } {
  const negative = scaled < 0n;
  const abs = (negative ? -scaled : scaled).toString().padStart(places + 1, "0");
  return {
    negative,
    whole: abs.slice(0, abs.length - places),
    fraction: places > 0 ? abs.slice(abs.length - places) : "",
  };
}

/** "1234.5000" -> "$1,234.50"; "-0.5" -> "-$0.50". With `signed`, positives get "+". */
export function formatMoney(
  value: string | null | undefined,
  options: { signed?: boolean } = {},
): string {
  if (value === null || value === undefined) return "–";
  const { negative, whole, fraction } = splitScaled(toScaled(value, 2), 2);
  const nonZero = whole !== "0" || fraction !== "00";
  const sign = negative ? "-" : options.signed && nonZero ? "+" : "";
  return `${sign}$${groupThousands(whole)}.${fraction}`;
}

/** A contract price in cents: "0.4500" -> "45¢", "0.4550" -> "45.5¢". */
export function formatPrice(value: string | null | undefined): string {
  if (value === null || value === undefined) return "–";
  const { negative, whole, fraction } = splitScaled(toScaled(value, 4), 2);
  const trimmed = fraction.replace(/0+$/, "");
  return `${negative ? "-" : ""}${whole}${trimmed ? `.${trimmed}` : ""}¢`;
}

/** A probability as a percentage: "0.5200" -> "52%", "0.5250" -> "52.5%". */
export function formatProbability(value: string | null | undefined): string {
  return formatPrice(value).replace("¢", "%");
}

/** A contract count without trailing zeros: "2.00" -> "2", "3.50" -> "3.5". */
export function formatCount(value: string | null | undefined): string {
  if (value === null || value === undefined) return "–";
  const { negative, whole, fraction } = splitScaled(toScaled(value, 2), 2);
  const trimmed = fraction.replace(/0+$/, "");
  return `${negative ? "-" : ""}${groupThousands(whole)}${trimmed ? `.${trimmed}` : ""}`;
}

/** "pos", "neg" or "zero", for colouring P&L. */
export function tone(value: string | null | undefined): "pos" | "neg" | "zero" {
  if (value === null || value === undefined) return "zero";
  const scaled = toScaled(value, 4);
  return scaled > 0n ? "pos" : scaled < 0n ? "neg" : "zero";
}

/** Subtracts two decimal strings exactly (4 places), e.g. equity now minus at the start. */
export function subtractMoney(a: string, b: string): string {
  const { negative, whole, fraction } = splitScaled(toScaled(a, 4) - toScaled(b, 4), 4);
  return `${negative ? "-" : ""}${whole}.${fraction}`;
}

/** For chart coordinates only. Never use the result for arithmetic or display. */
export function toChartNumber(value: string): number {
  return Number(value);
}

/** "3m ago", "2h ago", "just now"; or "never" for null. */
export function timeAgo(iso: string | null | undefined, now: Date = new Date()): string {
  if (!iso) return "never";
  const seconds = Math.round((now.getTime() - new Date(iso).getTime()) / 1000);
  if (seconds < 10) return "just now";
  if (seconds < 60) return `${seconds}s ago`;
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes}m ago`;
  const hours = Math.floor(minutes / 60);
  if (hours < 48) return `${hours}h ago`;
  return `${Math.floor(hours / 24)}d ago`;
}

/** Local date and time, e.g. "Dec 7, 3:04:05 PM". */
export function formatTime(iso: string | null | undefined): string {
  if (!iso) return "–";
  return new Date(iso).toLocaleString(undefined, {
    month: "short",
    day: "numeric",
    hour: "numeric",
    minute: "2-digit",
    second: "2-digit",
  });
}

/** Exact cost of `count` contracts at `price`, as a decimal string: ("0.45", "3") -> "1.350000". */
export function contractCost(price: string, count: string): string {
  const { negative, whole, fraction } = splitScaled(toScaled(price, 4) * toScaled(count, 2), 6);
  return `${negative ? "-" : ""}${whole}.${fraction}`;
}
