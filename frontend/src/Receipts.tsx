import { useEffect, useState } from "react";
import {
  api,
  type ExportResult,
  formatBytes,
  formatCount,
  formatDateTime,
  plural,
  type Receipts as ReceiptData,
} from "./api";
import { Button, Notice, Table } from "./components";

export default function Receipts({
  version,
  onError,
  onChanged,
}: {
  version: number;
  onError: (message: string) => void;
  onChanged: () => void;
}) {
  const [data, setData] = useState<ReceiptData | null>(null);
  const [result, setResult] = useState<ExportResult | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    api
      .receipts()
      .then(setData)
      .catch((e: Error) => onError(e.message));
  }, [version, onError]);

  const exportNow = () => {
    setBusy(true);
    api
      .exportReceipts()
      .then((r) => {
        setResult(r);
        onChanged();
      })
      .catch((e: Error) => onError(e.message))
      .finally(() => setBusy(false));
  };

  if (!data) return null;

  return (
    <section className="space-y-4">
      <div className="flex flex-wrap items-start gap-4 rounded-xl border border-slate-900/10 bg-white p-5">
        <div className="min-w-0 flex-1 space-y-1">
          <h2 className="text-base font-medium">
            {data.pending === 0
              ? "All receipts with PDF attachments are exported"
              : `${plural(data.pending, "receipt")} with PDF attachments not exported yet`}
          </h2>
          <p className="text-sm text-slate-500">
            Cleanup plans run only after this step or with an explicit skip. Export folder:{" "}
            <code className="font-mono text-xs break-all text-slate-700">{data.directory}</code>
          </p>
        </div>
        <Button kind="primary" onClick={exportNow} disabled={busy || data.pending === 0}>
          Export PDFs
        </Button>
      </div>

      {result && (
        <Notice kind={result.problems.length ? "error" : "info"}>
          Checked {plural(result.messages, "message")}: {formatCount(result.exported)} PDFs written,{" "}
          {formatCount(result.already_exported)} already present, {formatCount(result.no_valid_pdf)} without
          a valid PDF.
          {result.problems.length > 0 && (
            <ul className="mt-2 list-disc pl-5">
              {result.problems.slice(0, 20).map((p, i) => (
                <li key={i}>{p}</li>
              ))}
            </ul>
          )}
        </Notice>
      )}

      {data.exported.length > 0 && (
        <Table
          head={["File", "Sender domain", "Subject", "Size", "Exported"]}
          align={["left", "left", "left", "right"]}
        >
          {data.exported.map((r) => (
            <tr key={r.file}>
              <td className="font-mono text-xs">{r.file}</td>
              <td className="text-slate-700">{r.sender_domain ?? "-"}</td>
              <td className="text-slate-700">{r.subject ?? "-"}</td>
              <td className="text-right whitespace-nowrap">{formatBytes(r.size_bytes)}</td>
              <td className="whitespace-nowrap text-slate-700">{formatDateTime(r.exported_at)}</td>
            </tr>
          ))}
        </Table>
      )}

      {data.rejected.length > 0 && (
        <Notice kind="info">
          Attachments rejected as not a valid PDF
          <ul className="mt-1 list-disc pl-5">
            {data.rejected.map((r, i) => (
              <li key={i}>{r.detail || "No PDF part found"}</li>
            ))}
          </ul>
        </Notice>
      )}
    </section>
  );
}
