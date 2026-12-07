/** Small presentational building blocks shared by every page. */

import { formatMoney, tone } from "@/lib/format";

export function Card({
  title,
  action,
  children,
  className = "",
}: {
  title?: string;
  action?: React.ReactNode;
  children: React.ReactNode;
  className?: string;
}) {
  return (
    <section className={`rounded-xl border border-edge bg-panel p-4 ${className}`}>
      {(title || action) && (
        <div className="mb-3 flex items-center justify-between gap-2">
          {title && <h2 className="text-sm font-semibold text-muted">{title}</h2>}
          {action}
        </div>
      )}
      {children}
    </section>
  );
}

export function Stat({
  label,
  value,
  hint,
  valueTone,
}: {
  label: string;
  value: React.ReactNode;
  hint?: React.ReactNode;
  valueTone?: string | null;
}) {
  const colour =
    valueTone === undefined
      ? ""
      : { pos: "text-gain", neg: "text-loss", zero: "" }[tone(valueTone)];
  return (
    <div className="rounded-xl border border-edge bg-panel p-4">
      <div className="text-xs uppercase tracking-wide text-muted">{label}</div>
      <div className={`mt-1 text-2xl font-semibold ${colour}`}>{value}</div>
      {hint && <div className="mt-1 text-xs text-muted">{hint}</div>}
    </div>
  );
}

const BADGE_TONES = {
  green: "bg-gain/15 text-gain",
  red: "bg-loss/15 text-loss",
  blue: "bg-accent/15 text-accent",
  grey: "bg-edge text-muted",
  amber: "bg-amber-500/15 text-amber-400",
} as const;

export function Badge({
  children,
  colour = "grey",
}: {
  children: React.ReactNode;
  colour?: keyof typeof BADGE_TONES;
}) {
  return (
    <span className={`inline-block rounded px-1.5 py-0.5 text-xs font-medium ${BADGE_TONES[colour]}`}>
      {children}
    </span>
  );
}

/** A signed dollar amount from the API, green when positive and red when negative. */
export function Money({ value }: { value: string }) {
  const colour = { pos: "text-gain", neg: "text-loss", zero: "" }[tone(value)];
  return <span className={colour}>{formatMoney(value, { signed: true })}</span>;
}

export function Empty({ children }: { children: React.ReactNode }) {
  return <p className="py-6 text-center text-sm text-muted">{children}</p>;
}

export function ErrorNote({ error }: { error: unknown }) {
  if (!error) return null;
  return (
    <p className="rounded border border-loss/40 bg-loss/10 p-2 text-sm text-loss">
      {error instanceof Error ? error.message : String(error)}
    </p>
  );
}

export function Table({ head, children }: { head: string[]; children: React.ReactNode }) {
  return (
    <div className="overflow-x-auto">
      <table className="w-full text-left text-sm">
        <thead className="text-xs uppercase text-muted">
          <tr>
            {head.map((h) => (
              <th key={h} className="whitespace-nowrap px-2 py-2 font-medium">
                {h}
              </th>
            ))}
          </tr>
        </thead>
        <tbody className="divide-y divide-edge">{children}</tbody>
      </table>
    </div>
  );
}

export function Td({ children, className = "" }: { children: React.ReactNode; className?: string }) {
  return <td className={`whitespace-nowrap px-2 py-2 ${className}`}>{children}</td>;
}

export function Button({
  variant = "default",
  ...props
}: React.ButtonHTMLAttributes<HTMLButtonElement> & { variant?: "default" | "danger" | "ghost" }) {
  const styles = {
    default: "bg-accent/90 text-black hover:bg-accent",
    danger: "bg-loss text-white hover:bg-red-600",
    ghost: "border border-edge text-muted hover:text-white",
  }[variant];
  return (
    <button
      {...props}
      className={`rounded-lg px-3 py-1.5 text-sm font-semibold disabled:opacity-50 ${styles} ${props.className ?? ""}`}
    />
  );
}
