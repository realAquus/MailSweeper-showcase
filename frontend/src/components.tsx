import type { ReactNode } from "react";

export function Button({
  children,
  onClick,
  disabled,
  kind = "secondary",
}: {
  children: ReactNode;
  onClick: () => void;
  disabled?: boolean;
  kind?: "primary" | "secondary" | "danger";
}) {
  const styles = {
    primary: "bg-slate-900 text-white hover:bg-slate-700",
    secondary: "border border-slate-900/10 bg-white text-slate-900 hover:bg-slate-100",
    danger: "bg-red-700 text-white hover:bg-red-800",
  }[kind];
  return (
    <button
      type="button"
      onClick={onClick}
      disabled={disabled}
      className={`inline-flex h-8 shrink-0 items-center rounded-lg px-3 text-sm font-medium whitespace-nowrap transition-[background-color,transform] duration-150 ease-out active:scale-[0.98] disabled:pointer-events-none disabled:opacity-40 ${styles}`}
    >
      {children}
    </button>
  );
}

export function Notice({ kind, children }: { kind: "error" | "info"; children: ReactNode }) {
  const styles =
    kind === "error"
      ? "border-red-700/20 bg-red-50 text-red-900"
      : "border-slate-900/10 bg-white text-slate-700";
  return (
    <div role={kind === "error" ? "alert" : "status"} className={`rounded-lg border px-4 py-3 text-sm ${styles}`}>
      {children}
    </div>
  );
}

/** Column alignment: numbers align right in one column. */
export type Align = "left" | "right";

export function Table({
  head,
  align = [],
  children,
}: {
  head: string[];
  align?: Align[];
  children: ReactNode;
}) {
  return (
    <div className="overflow-x-auto rounded-xl border border-slate-900/10 bg-white">
      <table className="w-full text-left text-sm [&_td]:px-4 [&_td]:py-3 [&_td]:align-top">
        <thead className="border-b border-slate-900/10 bg-slate-50 text-xs text-slate-500">
          <tr>
            {head.map((h, i) => (
              <th
                key={`${h}-${i}`}
                scope="col"
                className={`h-9 px-4 font-medium ${align[i] === "right" ? "text-right" : ""}`}
              >
                {h}
              </th>
            ))}
          </tr>
        </thead>
        <tbody className="divide-y divide-slate-900/5">{children}</tbody>
      </table>
    </div>
  );
}

export function Counts({ values }: { values: Record<string, number> }) {
  const entries = Object.entries(values);
  if (entries.length === 0) return null;
  return (
    <span className="flex flex-wrap gap-x-4">
      {entries.map(([key, n]) => (
        <span key={key} className="whitespace-nowrap">
          <span className="font-mono text-xs">{key}</span> {n}
        </span>
      ))}
    </span>
  );
}

export function SectionTitle({ children }: { children: ReactNode }) {
  return <h2 className="text-sm font-medium text-slate-900">{children}</h2>;
}
