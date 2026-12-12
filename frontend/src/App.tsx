import { useCallback, useEffect, useState } from "react";
import { ApiError, api, Category, formatCount, type Status, takeTokenFromUrl } from "./api";
import ClusterReview from "./ClusterReview";
import { Button, Notice } from "./components";
import Receipts from "./Receipts";
import RollbackHistory from "./RollbackHistory";

const TABS = ["Cluster review", "Receipts", "Rollback history"] as const;
type Tab = (typeof TABS)[number];

export default function App() {
  const [token] = useState(() => takeTokenFromUrl());
  const [tab, setTab] = useState<Tab>("Cluster review");
  const [status, setStatus] = useState<Status | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [version, setVersion] = useState(0);
  const [useLlm, setUseLlm] = useState(true);
  const [busy, setBusy] = useState(false);

  const reportError = useCallback((message: string) => setError(message), []);
  const changed = useCallback(() => setVersion((v) => v + 1), []);

  useEffect(() => {
    if (!token) return;
    api
      .status()
      .then(setStatus)
      .catch((e: Error) =>
        setError(e instanceof ApiError && e.status === 401 ? "Session token rejected" : e.message),
      );
  }, [token, version]);

  if (!token) {
    return (
      <main className="mx-auto max-w-3xl px-8 py-6">
        <h1 className="text-lg font-semibold">MailSweeper</h1>
        <div className="mt-4">
          <Notice kind="error">
            No session token. Start the server with <code>mailsweeper serve</code> and open the link
            it prints.
          </Notice>
        </div>
      </main>
    );
  }

  const refresh = () => {
    setBusy(true);
    setError(null);
    api
      .refresh(useLlm)
      .then(changed)
      .catch((e: Error) => setError(e.message))
      .finally(() => setBusy(false));
  };

  return (
    <main className="mx-auto max-w-7xl space-y-6 px-8 py-6">
      <header className="flex flex-wrap items-center gap-x-4 gap-y-2">
        <h1 className="text-lg font-semibold">MailSweeper</h1>
        {status && (
          <span className="text-sm text-slate-500">
            {status.account} - {formatCount(status.messages)} messages - cleanup target:{" "}
            {status.cleanup_target}
          </span>
        )}
        <span className="flex-1" />
        <label className="flex items-center gap-2 text-sm text-slate-700">
          <input type="checkbox" checked={useLlm} onChange={(e) => setUseLlm(e.target.checked)} />
          Stage 2 ({status?.llm_provider ?? "model"})
        </label>
        <Button kind="primary" onClick={refresh} disabled={busy}>
          {busy ? "Refreshing..." : "Refresh"}
        </Button>
      </header>

      {status?.synced && <Summary counts={status.counts} />}
      {status && !status.synced && (
        <Notice kind="info">No mailbox data yet. Use Refresh to sync (read-only) and classify.</Notice>
      )}
      {error && (
        <Notice kind="error">
          <span className="flex items-start gap-4">
            <span className="flex-1">{error}</span>
            <button type="button" className="font-medium underline" onClick={() => setError(null)}>
              Dismiss
            </button>
          </span>
        </Notice>
      )}

      <nav className="flex gap-6 border-b border-slate-900/10" role="tablist" aria-label="Sections">
        {TABS.map((t) => (
          <button
            key={t}
            type="button"
            role="tab"
            aria-selected={tab === t}
            onClick={() => setTab(t)}
            className={`-mb-px flex h-10 items-center gap-2 border-b-2 text-sm transition-colors duration-150 ease-out ${
              tab === t
                ? "border-slate-900 font-medium text-slate-900"
                : "border-transparent text-slate-500 hover:text-slate-900"
            }`}
          >
            {t}
            {t === "Receipts" && status && status.pending_receipts > 0 && (
              <span className="font-mono text-xs text-slate-500">{status.pending_receipts}</span>
            )}
          </button>
        ))}
      </nav>

      {status?.synced && (
        <>
          <div role="tabpanel" aria-label="Cluster review" hidden={tab !== "Cluster review"}>
            <ClusterReview version={version} onError={reportError} onChanged={changed} />
          </div>
          <div role="tabpanel" aria-label="Receipts" hidden={tab !== "Receipts"}>
            <Receipts version={version} onError={reportError} onChanged={changed} />
          </div>
          <div role="tabpanel" aria-label="Rollback history" hidden={tab !== "Rollback history"}>
            <RollbackHistory
              version={version}
              interrupted={status.interrupted_batches}
              onError={reportError}
              onChanged={changed}
            />
          </div>
        </>
      )}
    </main>
  );
}

/** Category totals grouped by what MailSweeper does with them. */
const GROUPS: { label: string; dot: string; parts: [Category, string][] }[] = [
  {
    label: "Protected",
    dot: "bg-emerald-600",
    parts: [
      [Category.PROTECTED_HUMAN, "personal"],
      [Category.PROTECTED_CRITICAL, "critical"],
    ],
  },
  {
    label: "Kept for review",
    dot: "bg-amber-500",
    parts: [
      [Category.KEEP_REVIEW, "default keep"],
      [Category.AMBIGUOUS_SHOP, "unclassified shop mail"],
    ],
  },
  {
    label: "Invoices and receipts",
    dot: "bg-sky-600",
    parts: [[Category.INVOICE_RECEIPT, "archive only, never cleaned up"]],
  },
  {
    label: "Cleanup candidates",
    dot: "bg-slate-400",
    parts: [
      [Category.PROMO_NEWSLETTER, "newsletters"],
      [Category.OTP_EXPIRED, "expired codes"],
      [Category.SOCIAL_PING, "social"],
    ],
  },
];

function Summary({ counts }: { counts: Status["counts"] }) {
  return (
    <dl className="grid grid-cols-2 gap-3 lg:grid-cols-4" aria-label="Messages by category">
      {GROUPS.map((g) => {
        const total = g.parts.reduce((sum, [c]) => sum + (counts[c] ?? 0), 0);
        return (
          <div key={g.label} className="rounded-xl border border-slate-900/10 bg-white px-4 py-3">
            <dt className="flex items-center gap-2 text-sm text-slate-500">
              <span className={`size-2 rounded-full ${g.dot}`} aria-hidden="true" />
              {g.label}
            </dt>
            <dd className="mt-1 text-2xl font-medium tabular-nums">{formatCount(total)}</dd>
            <dd className="mt-1 text-xs text-slate-500 tabular-nums">
              {g.parts.map(([c, name]) => `${formatCount(counts[c] ?? 0)} ${name}`).join(", ")}
            </dd>
          </div>
        );
      })}
    </dl>
  );
}
