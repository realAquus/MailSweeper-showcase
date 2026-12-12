import { useEffect, useState } from "react";
import {
  api,
  type Batch,
  formatCount,
  formatDateTime,
  type Plan,
  plural,
  type RollbackResult,
  stateLabel,
} from "./api";
import { Button, Notice, SectionTitle, Table } from "./components";

const ROLLBACK_STATES = new Set(["done", "partial", "recovered"]);

export default function RollbackHistory({
  version,
  interrupted,
  onError,
  onChanged,
}: {
  version: number;
  interrupted: number;
  onError: (message: string) => void;
  onChanged: () => void;
}) {
  const [batches, setBatches] = useState<Batch[]>([]);
  const [plans, setPlans] = useState<Plan[]>([]);
  const [preview, setPreview] = useState<{ batch: number; result: RollbackResult } | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    Promise.all([api.batches(), api.plans()])
      .then(([b, p]) => {
        setBatches(b);
        setPlans(p);
      })
      .catch((e: Error) => onError(e.message));
  }, [version, onError]);

  const act = (work: Promise<void>) => {
    setBusy(true);
    work.catch((e: Error) => onError(e.message)).finally(() => setBusy(false));
  };

  const previewRollback = (batch: number) =>
    act(api.rollback(batch, true).then((result) => setPreview({ batch, result })));

  const confirmRollback = (batch: number) =>
    act(
      api.rollback(batch, false).then((r) => {
        setPreview(null);
        setMessage(`Batch ${batch}: ${plural(r.restored, "message")} moved back, ${formatCount(r.failed)} not found`);
        onChanged();
      }),
    );

  const recover = () =>
    act(
      api.recover().then((r) => {
        setMessage(
          `Recovered ${plural(r.batches, "batch", "batches")}: ${formatCount(r.confirmed_moved)} moved, ${formatCount(r.not_moved)} not moved, ${formatCount(r.lost)} not found`,
        );
        onChanged();
      }),
    );

  return (
    <section className="space-y-6">
      {interrupted > 0 && (
        <Notice kind="error">
          <span className="flex items-center gap-4">
            <span className="flex-1">
              {plural(interrupted, "batch", "batches")} interrupted. Recover checks each message on the
              server and updates the journal.
            </span>
            <Button onClick={recover} disabled={busy}>
              Recover
            </Button>
          </span>
        </Notice>
      )}
      {message && <Notice kind="info">{message}</Notice>}

      <div className="space-y-3">
        <SectionTitle>Batches</SectionTitle>
        {batches.length === 0 ? (
          <Notice kind="info">No batches yet</Notice>
        ) : (
          <Table
            head={["Batch", "Plan", "Status", "Moved", "Skipped", "Failed", "Receipts", "Started", ""]}
            align={["left", "left", "left", "right", "right", "right"]}
          >
            {batches.map((b) => (
              <tr key={b.id}>
                <td>{b.id}</td>
                <td>{b.plan_id}</td>
                <td data-testid={`batch-${b.id}-status`}>{stateLabel(b.status)}</td>
                <td className="text-right">{formatCount(b.moved)}</td>
                <td className="text-right">{formatCount(b.skipped)}</td>
                <td className="text-right">{formatCount(b.failed)}</td>
                <td className="text-slate-700">{stateLabel(b.receipt_gate)}</td>
                <td className="whitespace-nowrap text-slate-700">{formatDateTime(b.started_at)}</td>
                <td className="py-2! text-right whitespace-nowrap">
                  {ROLLBACK_STATES.has(b.status) &&
                    (preview?.batch === b.id ? (
                      <span className="inline-flex items-center gap-2">
                        <span className="text-xs text-slate-500">
                          {plural(preview.result.would_restore, "message")}
                        </span>
                        <Button kind="danger" onClick={() => confirmRollback(b.id)} disabled={busy}>
                          Confirm rollback
                        </Button>
                        <Button onClick={() => setPreview(null)}>Cancel</Button>
                      </span>
                    ) : (
                      <Button onClick={() => previewRollback(b.id)} disabled={busy}>
                        Roll back
                      </Button>
                    ))}
                </td>
              </tr>
            ))}
          </Table>
        )}
      </div>

      <div className="space-y-3">
        <SectionTitle>Plans</SectionTitle>
        {plans.length === 0 ? (
          <Notice kind="info">No plans yet</Notice>
        ) : (
          <Table head={["Plan", "Status", "Messages", "Created", "Integrity"]} align={["left", "left", "right"]}>
            {plans.map((p) => (
              <tr key={p.id}>
                <td>{p.id}</td>
                <td>{stateLabel(p.status)}</td>
                <td className="text-right">{formatCount(p.item_count)}</td>
                <td className="whitespace-nowrap text-slate-700">{formatDateTime(p.created_at)}</td>
                <td className={p.integrity_ok ? "text-slate-700" : "text-red-700"}>
                  {p.integrity_ok ? "Intact" : "Modified"}
                </td>
              </tr>
            ))}
          </Table>
        )}
      </div>
    </section>
  );
}
