import { useCallback, useEffect, useMemo, useState } from "react";
import {
  api,
  type Cluster,
  type ClusterAction,
  categoryLabel,
  type ExecuteResult,
  formatBytes,
  formatCount,
  formatDate,
  type Plan,
  plural,
  stateLabel,
} from "./api";
import { Button, Counts, Notice, Table } from "./components";

const FILTERS: { action: ClusterAction; label: string }[] = [
  { action: "TRASH_BATCH", label: "Cleanup proposals" },
  { action: "SAFE_ARCHIVE", label: "Receipts to archive" },
  { action: "KEEP_PROTECTED", label: "Protected" },
];

export default function ClusterReview({
  version,
  onError,
  onChanged,
}: {
  version: number;
  onError: (message: string) => void;
  onChanged: () => void;
}) {
  const [clusters, setClusters] = useState<Cluster[]>([]);
  const [filter, setFilter] = useState<ClusterAction>("TRASH_BATCH");
  const [selected, setSelected] = useState<Set<number>>(new Set());
  const [plan, setPlan] = useState<Plan | null>(null);

  useEffect(() => {
    api
      .clusters()
      .then((data) => {
        setClusters(data);
        setSelected(new Set());
      })
      .catch((e: Error) => onError(e.message));
  }, [version, onError]);

  const shown = useMemo(() => clusters.filter((c) => c.action === filter), [clusters, filter]);
  const selectable = filter !== "KEEP_PROTECTED";

  const toggle = (id: number) => {
    const next = new Set(selected);
    if (next.has(id)) next.delete(id);
    else next.add(id);
    setSelected(next);
  };

  const createPlan = () => {
    api
      .createPlan([...selected])
      .then((created) => {
        setPlan(created);
        setSelected(new Set());
        onChanged();
      })
      .catch((e: Error) => onError(e.message));
  };

  return (
    <section className="space-y-4">
      <div className="flex flex-wrap items-center gap-3">
        <div
          className="inline-flex rounded-lg border border-slate-900/10 bg-white p-0.5"
          role="group"
          aria-label="Cluster filter"
        >
          {FILTERS.map((f) => (
            <button
              key={f.action}
              type="button"
              aria-pressed={filter === f.action}
              onClick={() => setFilter(f.action)}
              className={`flex h-7 items-center gap-2 rounded-md px-3 text-sm transition-colors duration-150 ease-out ${
                filter === f.action
                  ? "bg-slate-900 font-medium text-white"
                  : "text-slate-600 hover:bg-slate-100 hover:text-slate-900"
              }`}
            >
              {f.label}
              <span
                className={`font-mono text-xs ${filter === f.action ? "text-slate-300" : "text-slate-500"}`}
              >
                {clusters.filter((c) => c.action === f.action).length}
              </span>
            </button>
          ))}
        </div>
        <span className="flex-1" />
        {selectable && (
          <>
            <Button onClick={() => setSelected(new Set(shown.map((c) => c.id)))} disabled={!shown.length}>
              Select all shown
            </Button>
            <Button kind="primary" onClick={createPlan} disabled={selected.size === 0}>
              Create plan ({selected.size})
            </Button>
          </>
        )}
      </div>

      {filter === "KEEP_PROTECTED" && (
        <Notice kind="info">Protected clusters are never moved and cannot be selected.</Notice>
      )}

      {shown.length === 0 ? (
        <Notice kind="info">No clusters in this group. Use Refresh to sync and classify.</Notice>
      ) : (
        <Table
          head={["", "Sender", "Category", "Messages", "Size", "Newest", "Sample subjects"]}
          align={["left", "left", "left", "right", "right"]}
        >
          {shown.map((c) => (
            <tr key={c.id} className={selected.has(c.id) ? "bg-slate-50" : undefined}>
              <td className="w-10">
                {selectable ? (
                  <input
                    type="checkbox"
                    aria-label={`Select ${c.sender}`}
                    checked={selected.has(c.id)}
                    onChange={() => toggle(c.id)}
                    className="mt-0.5 size-4"
                  />
                ) : (
                  <span className="text-xs text-slate-500">Kept</span>
                )}
              </td>
              <td className="max-w-80">
                <div className="font-mono text-xs text-slate-900">{c.sender}</div>
                {c.list_unsubscribe && (
                  <div
                    className="mt-1 truncate font-mono text-xs text-slate-500"
                    title="List-Unsubscribe header. MailSweeper never opens it."
                  >
                    {c.list_unsubscribe}
                  </div>
                )}
              </td>
              <td className="whitespace-nowrap text-slate-700">{categoryLabel(c.category)}</td>
              <td className="text-right">{formatCount(c.message_count)}</td>
              <td className="text-right whitespace-nowrap">{formatBytes(c.total_bytes)}</td>
              <td className="whitespace-nowrap text-slate-700">{formatDate(c.newest_date)}</td>
              <td className="w-96 max-w-96 text-slate-600">
                {c.sample_subjects.map((s, i) => (
                  <div key={i} className="truncate">
                    {s}
                  </div>
                ))}
              </td>
            </tr>
          ))}
        </Table>
      )}

      {plan && <PlanPanel plan={plan} onError={onError} onChanged={onChanged} />}
    </section>
  );
}

function PlanPanel({
  plan,
  onError,
  onChanged,
}: {
  plan: Plan;
  onError: (message: string) => void;
  onChanged: () => void;
}) {
  const [code, setCode] = useState("");
  const [skipReceipts, setSkipReceipts] = useState(false);
  const [result, setResult] = useState<ExecuteResult | null>(null);
  const [busy, setBusy] = useState(false);

  const run = useCallback(
    (dryRun: boolean) => {
      setBusy(true);
      api
        .execute(plan.id, {
          dry_run: dryRun,
          confirm: dryRun ? undefined : code,
          skip_receipt_export: skipReceipts,
        })
        .then((r) => {
          setResult(r);
          if (!dryRun) onChanged();
        })
        .catch((e: Error) => onError(e.message))
        .finally(() => setBusy(false));
    },
    [plan.id, code, skipReceipts, onChanged, onError],
  );

  const executed = result !== null && !result.dry_run;

  return (
    <div className="space-y-4 rounded-xl border border-slate-900/10 bg-white p-5" aria-label={`Plan ${plan.id}`}>
      <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
        <h2 className="text-base font-medium">
          Plan {plan.id}: {plural(plan.item_count, "message")}
        </h2>
        <p className="text-sm text-slate-500">
          Messages are moved, never deleted. Every batch can be rolled back.
        </p>
      </div>
      <Table head={["Action", "Destination", "Sender", "Category", "Messages"]} align={["left", "left", "left", "left", "right"]}>
        {plan.rows.map((r) => {
          const [category, sender] = r.cluster_key.split("|", 2);
          return (
            <tr key={`${r.action}-${r.cluster_key}`}>
              <td>{stateLabel(r.action)}</td>
              <td className="font-mono text-xs">{r.destination}</td>
              <td className="font-mono text-xs">{sender ?? r.cluster_key}</td>
              <td className="text-slate-700">{sender ? categoryLabel(category ?? "") : "-"}</td>
              <td className="text-right">{formatCount(r.count)}</td>
            </tr>
          );
        })}
      </Table>

      {!executed && (
        <div className="flex flex-wrap items-center gap-x-4 gap-y-3">
          <span className="flex items-center gap-2 text-sm text-slate-700">
            Confirmation code
            <code className="rounded-md border border-slate-900/10 bg-slate-50 px-2 py-0.5 font-mono text-sm text-slate-900 shadow-[inset_0_-1px_0_rgba(15,23,42,0.1)]">
              {plan.confirmation_code}
            </code>
          </span>
          <label className="flex items-center gap-2 text-sm text-slate-700">
            Type the confirmation code
            <input
              value={code}
              onChange={(e) => setCode(e.target.value.trim())}
              className="h-8 w-28 rounded-lg border border-slate-900/15 bg-white px-2 font-mono text-sm"
              autoComplete="off"
              spellCheck={false}
            />
          </label>
          <label className="flex items-center gap-2 text-sm text-slate-700">
            <input type="checkbox" checked={skipReceipts} onChange={(e) => setSkipReceipts(e.target.checked)} />
            Skip receipt export
          </label>
          <span className="flex-1" />
          <Button onClick={() => run(true)} disabled={busy}>
            Dry run
          </Button>
          <Button kind="danger" onClick={() => run(false)} disabled={busy || code !== plan.confirmation_code}>
            Move messages
          </Button>
        </div>
      )}

      {result && (
        <Notice kind="info">
          <div className="space-y-1">
            <p>
              {result.dry_run ? (
                <>Dry run: {plural(result.would_move, "message")} would move. Nothing was changed.</>
              ) : (
                <>
                  Batch {result.batch_id}: {plural(result.moved, "message")} moved. Undo it in Rollback
                  history.
                </>
              )}
            </p>
            {result.dry_run && <Counts values={result.by_destination} />}
            {result.blockers.length > 0 && (
              <ul className="list-disc pl-5 text-red-800">
                {result.blockers.map((b) => (
                  <li key={b}>Blocks execution: {b}</li>
                ))}
              </ul>
            )}
            {result.skipped > 0 && (
              <div className="flex flex-wrap gap-x-2">
                Skipped {formatCount(result.skipped)}: <Counts values={result.skip_reasons} />
              </div>
            )}
          </div>
        </Notice>
      )}
    </div>
  );
}
