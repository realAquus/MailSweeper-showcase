// Client for the local MailSweeper API. The session token arrives once in the URL
// fragment (never sent to the server as part of a URL), is kept in sessionStorage
// for this tab only, and is removed from the address bar.

const TOKEN_KEY = "mailsweeper.token";

export function takeTokenFromUrl(): string | null {
  const match = /(?:^#|&)token=([A-Za-z0-9_-]{32,128})(?:&|$)/.exec(window.location.hash);
  if (match?.[1]) {
    sessionStorage.setItem(TOKEN_KEY, match[1]);
    history.replaceState(null, "", window.location.pathname + window.location.search);
  }
  return sessionStorage.getItem(TOKEN_KEY);
}

export class ApiError extends Error {
  readonly status: number;

  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

async function request<T>(method: "GET" | "POST", path: string, body?: unknown): Promise<T> {
  const token = sessionStorage.getItem(TOKEN_KEY) ?? "";
  const headers: Record<string, string> = { Authorization: `Bearer ${token}` };
  if (method === "POST") {
    headers["Content-Type"] = "application/json";
  }
  const response = await fetch(`/api${path}`, {
    method,
    headers,
    body: method === "POST" ? JSON.stringify(body ?? {}) : undefined,
    credentials: "omit",
    cache: "no-store",
    redirect: "error",
  });
  const data: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    const detail =
      data && typeof data === "object" && "detail" in data ? String(data.detail) : "";
    throw new ApiError(response.status, detail || `request failed (${response.status})`);
  }
  return data as T;
}

export const Category = {
  PROTECTED_CRITICAL: "PROTECTED_CRITICAL",
  PROTECTED_HUMAN: "PROTECTED_HUMAN",
  INVOICE_RECEIPT: "INVOICE_RECEIPT",
  OTP_EXPIRED: "OTP_EXPIRED",
  PROMO_NEWSLETTER: "PROMO_NEWSLETTER",
  SOCIAL_PING: "SOCIAL_PING",
  AMBIGUOUS_SHOP: "AMBIGUOUS_SHOP",
  KEEP_REVIEW: "KEEP_REVIEW",
} as const;
export type Category = (typeof Category)[keyof typeof Category];
export type ClusterAction = "TRASH_BATCH" | "SAFE_ARCHIVE" | "KEEP_PROTECTED";

export interface Status {
  version: string;
  account: string;
  source: string;
  llm_provider: string;
  synced: boolean;
  messages: number;
  counts: Partial<Record<Category, number>>;
  pending_receipts: number;
  interrupted_batches: number;
  cleanup_target: string;
}

export interface Cluster {
  id: number;
  category: Category;
  action: ClusterAction;
  sender: string;
  message_count: number;
  total_bytes: number;
  oldest_date: string | null;
  newest_date: string | null;
  list_unsubscribe: string | null;
  sample_subjects: string[];
}

export interface Plan {
  id: number;
  status: "draft" | "executed" | "cancelled";
  created_at: string;
  executed_at: string | null;
  item_count: number;
  confirmation_code: string;
  integrity_ok: boolean;
  cleanup_folder: string;
  receipts_folder: string;
  rows: { action: string; destination: string; cluster_key: string; count: number }[];
}

export interface ExecuteResult {
  dry_run: boolean;
  batch_id: number | null;
  would_move: number;
  moved: number;
  skipped: number;
  by_destination: Record<string, number>;
  skip_reasons: Record<string, number>;
  blockers: string[];
}

export interface Receipts {
  directory: string;
  pending: number;
  exported: {
    file: string;
    size_bytes: number;
    exported_at: string;
    sender_domain: string | null;
    subject: string | null;
  }[];
  rejected: { detail: string; checked_at: string }[];
}

export interface ExportResult {
  messages: number;
  exported: number;
  already_exported: number;
  no_valid_pdf: number;
  problems: string[];
}

export interface Batch {
  id: number;
  plan_id: number;
  status: string;
  receipt_gate: "passed" | "skipped";
  started_at: string;
  finished_at: string | null;
  moved: number;
  skipped: number;
  failed: number;
}

export interface RollbackResult {
  dry_run: boolean;
  would_restore: number;
  restored: number;
  failed: number;
  already_rolled_back: boolean;
}

export interface RecoverResult {
  batches: number;
  confirmed_moved: number;
  not_moved: number;
  lost: number;
}

export const api = {
  status: () => request<Status>("GET", "/status"),
  refresh: (useLlm: boolean) =>
    request<{ fetched: number; classified: number; llm_calls: number; clusters: number }>(
      "POST",
      "/refresh",
      { use_llm: useLlm },
    ),
  clusters: () => request<Cluster[]>("GET", "/clusters"),
  plans: () => request<Plan[]>("GET", "/plans"),
  createPlan: (clusterIds: number[]) =>
    request<Plan>("POST", "/plans", { cluster_ids: clusterIds }),
  execute: (planId: number, body: { dry_run: boolean; confirm?: string; skip_receipt_export: boolean }) =>
    request<ExecuteResult>("POST", `/plans/${planId}/execute`, body),
  receipts: () => request<Receipts>("GET", "/receipts"),
  exportReceipts: () => request<ExportResult>("POST", "/receipts/export"),
  batches: () => request<Batch[]>("GET", "/batches"),
  rollback: (batchId: number, dryRun: boolean) =>
    request<RollbackResult>("POST", `/batches/${batchId}/rollback`, { dry_run: dryRun }),
  recover: () => request<RecoverResult>("POST", "/recover"),
};

export function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

export function formatDate(value: string | null): string {
  return value ? value.slice(0, 10) : "-";
}

export function formatDateTime(value: string): string {
  return value.slice(0, 16).replace("T", " ");
}

export function formatCount(n: number): string {
  return n.toLocaleString("en-US");
}

/** "1 message", "3 messages", "2 batches". */
export function plural(n: number, singular: string, pluralForm = `${singular}s`): string {
  return `${formatCount(n)} ${n === 1 ? singular : pluralForm}`;
}

export const CATEGORY_LABEL: Record<Category, string> = {
  PROTECTED_CRITICAL: "Critical",
  PROTECTED_HUMAN: "Personal",
  INVOICE_RECEIPT: "Invoices and receipts",
  OTP_EXPIRED: "Expired codes",
  PROMO_NEWSLETTER: "Newsletters and promotions",
  SOCIAL_PING: "Social notifications",
  AMBIGUOUS_SHOP: "Unclassified shop mail",
  KEEP_REVIEW: "Kept for review",
};

export function categoryLabel(value: string): string {
  return CATEGORY_LABEL[value as Category] ?? value;
}

const STATE_LABEL: Record<string, string> = {
  rolled_back: "Rolled back",
};

/** Sentence case for server states such as "done" or "rolled_back". */
export function stateLabel(value: string): string {
  const known = STATE_LABEL[value];
  if (known) return known;
  const words = value.replaceAll("_", " ");
  return words.charAt(0).toUpperCase() + words.slice(1);
}
