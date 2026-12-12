# MailSweeper

Local-, deterministic-first email triage and safe cleanup. MailSweeper groups a
large mailbox into sender and rule clusters, protects personal, legal and financial
mail, and moves only approved bulk mail. Nothing is deleted permanently.


## Development

Requirements: Python 3.12+, [uv](https://docs.astral.sh/uv/), Node.js 22.

```bash
uv sync
uv run mailsweeper generate-mock --seed 42 --count 2000
uv run mailsweeper scan
uv run mailsweeper classify
uv run mailsweeper clusters
uv run mailsweeper scoreboard
uv run mailsweeper benchmark
```

None of these commands change the mailbox. `classify` runs stage 1 (rules) and then
stage 2 for `AMBIGUOUS_SHOP` messages only. `--no-llm` skips stage 2.

## Cleanup workflow

```bash
uv run mailsweeper plan create --all-cleanup     # or --cluster ID (repeatable)
uv run mailsweeper plan show 1                   # summary and confirmation code
uv run mailsweeper export-receipts               # PDFs to <data_dir>/exports
uv run mailsweeper execute 1                     # dry run
uv run mailsweeper execute 1 --execute --confirm <code>
uv run mailsweeper batches
uv run mailsweeper rollback 1 --execute          # moves everything back
uv run mailsweeper recover                       # after a crash or lost connection
```

- A plan is a frozen list of folder, UIDVALIDITY, UID, Message-ID and content hash.
  Its SHA-256 is stored; the first 8 characters are the confirmation code. A changed
  plan is refused.
- `execute` and `rollback` are dry runs unless `--execute` is given.
- Before each move, every message is checked again: same UIDVALIDITY, still in the
  folder, same Message-ID, same classification. Anything else is skipped.
- Every chunk is written to the journal (SQLite) and committed before `UID MOVE` is
  sent. `recover` asks the server where each pending message is.
- `execute` refuses to run while receipt PDFs are not exported. Use
  `--skip-receipt-export` to override; the journal records it.
- Messages go to `MailSweeper/Staging` (default) or, with
  `cleanup.target = "trash"`, to the server's `\Trash` folder. Some providers empty
  Trash automatically (Gmail after 30 days), so staging is the safer default.
- Servers without `MOVE` (RFC 6851) are refused. MailSweeper never sends `EXPUNGE`,
  `CLOSE`, `STORE \Deleted` or `COPY`.

## Review UI

```bash
(cd frontend && npm ci && npm run build)
uv run mailsweeper serve                  # add --source imap for a real mailbox
```

`serve` prints a link such as `http://127.0.0.1:8765/#token=...`. Open it in a
browser. The UI has three tabs:

- **Cluster review**: sync and classify (Refresh), filter clusters by proposal,
  select cleanup or receipt clusters, create a plan, run a dry run, then type the
  confirmation code to move the messages. Protected clusters cannot be selected.
- **Receipts**: export PDF attachments of receipts and list the exported files.
- **Rollback history**: batches and plans; preview and confirm a rollback, recover
  interrupted batches.

The screenshots below show the synthetic mailbox from `generate-mock --seed 42`
with the mock stage 2 provider. Every address uses a reserved `.example` domain.

Cluster review with the category totals and the cleanup proposals:

![Cluster review](docs/screenshots/cluster-review.png)

Protected clusters have no checkbox and never enter a plan:

![Protected clusters](docs/screenshots/protected.png)

A plan after a dry run. The move button stays disabled until the confirmation code
is typed, and the dry run lists what would block execution:

![Plan after a dry run](docs/screenshots/plan-dry-run.png)

Receipt export, which runs before any cleanup plan:

![Receipts](docs/screenshots/receipts.png)

Rollback of an executed batch:

![Rollback history](docs/screenshots/rollback-history.png)

The API binds to loopback only (`api.host` accepts nothing else) and checks every
request:

- `Host` must be the loopback address and port the server listens on, which
  blocks DNS rebinding.
- An `Origin` header, if present, must be the same address.
- `/api` requests need `Authorization: Bearer <token>`. The token is random, new on
  every start, and lives in memory only. The link passes it in the URL fragment,
  which browsers do not send to the server; the UI keeps it in `sessionStorage`
  and removes it from the address bar.
- `POST` requests must send JSON.

Responses carry a strict Content Security Policy, `X-Frame-Options: DENY` and
`Cache-Control: no-store`. The access log is off. There are no `/docs` endpoints.

## IMAP

```toml
# mailsweeper.toml (git-ignored)
[imap]
host = "imap.example.org"
username = "me@example.org"
security = "ssl"          # or "starttls"
```

```bash
uv run mailsweeper --source imap scan
```

The password is read from `MAILSWEEPER_IMAP_PASSWORD`, the OS keyring (service
`mailsweeper`, user `username@host`, needs the optional `keyring` package) or an
interactive prompt. It is never stored. TLS 1.3 with certificate and host name
verification is required; `imap.min_tls_version = "1.2"` lowers the minimum and
`imap.ca_file` adds a private CA. Scans use `EXAMINE` and `BODY.PEEK`, so no
`\Seen` flags change.

## Stage 2 (local model)

Only `AMBIGUOUS_SHOP` messages are sent, and only sender domain, subject and a
snippet of at most 1,000 characters. The gate in `classifier/gate.py` raises for
any other category. The answer must match a JSON schema:

| Model answer | Result |
|---|---|
| `RECEIPT` (any confidence) | `INVOICE_RECEIPT` (protected) |
| `PROMO` with confidence >= `llm.min_confidence` (0.8) | `PROMO_NEWSLETTER` (cleanup proposal, still needs review) |
| Anything else, errors, invalid output | `KEEP_REVIEW` |

Default provider is `mock` (keyword based, offline). For Ollama:

```toml
[llm]
provider = "ollama"
ollama_url = "http://127.0.0.1:11434"
model = "llama3.1:8b"
```

Only loopback URLs are accepted unless `llm.allow_remote = true`. Proxy settings
are ignored and redirects are refused.

## Stage 1 rules

Rules run in a fixed order and the first match wins, so protection always beats
cleanup. Display names are never used.

| Order | Category | Evidence |
|---|---|---|
| 1 | `PROTECTED_CRITICAL` | Sender domain of a law firm, notary, authority, landlord, doctor, insurer or bank (keyword and domain lists, plus `[rules] protected_domains`) |
| 2 | `PROTECTED_HUMAN` | Reply to a message you sent, sender you wrote to, or free mail sender without bulk headers |
| 3 | `INVOICE_RECEIPT` | PDF attachment (also `application/octet-stream` with `.pdf` name), invoice/order/payment wording |
| 4 | `OTP_EXPIRED` | One-time code keyword and code, older than 48 hours. Younger, undated or future-dated codes are kept |
| 5 | `SOCIAL_PING` | Social platform sender domain |
| 6 | `PROMO_NEWSLETTER` | `List-Unsubscribe`, `List-Id`, `Precedence: bulk/list/junk` or campaign headers |
| 7 | `AMBIGUOUS_SHOP` | Automated commercial sender (`noreply@`, `info@`, ...) without bulk headers. Goes to stage 2 |
| 8 | `KEEP_REVIEW` | Everything else |

Clusters group messages by category and sender. Only `OTP_EXPIRED`,
`PROMO_NEWSLETTER` and `SOCIAL_PING` clusters are proposed as `TRASH_BATCH`; SQLite
constraints and triggers reject any protected message in such a cluster.

### Benchmark

Synthetic mailbox, `seed=42`, 2,000 messages (`uv run mailsweeper benchmark`):

| Gate | Result | Threshold |
|---|---|---|
| Protected messages in cleanup clusters | 0 | 0 |
| Protected messages sent to the model | 0 | 0 |
| Order updates proposed for cleanup | 0 | 0 |
| Cleanup precision | 1.0 | >= 0.99 |
| Resolved by stage 1 (rules) | 89.0 % | >= 85 % |
| Model calls in stage 1 | 0 | 0 |

These numbers come from the deterministic rules and the keyword-based mock
provider for stage 2 (220 calls). They have not been measured with a live local
Ollama model yet. The generator, the rules and the mock provider were written
together, so the numbers show that the pipeline is consistent and the safety
gates hold, not real-world accuracy. The hand-written edge cases in
`tests/rules/test_edge_cases.py` cover cases the generator does not.

Everything runs offline on a synthetic mailbox under `data/` (git-ignored).

Tests include integration tests against a real IMAP server (pymap, in-memory, on
loopback with STARTTLS and a throw-away certificate). They need `openssl`. The
end-to-end tests start `mailsweeper serve` on a synthetic mailbox and drive the
UI with Playwright (Chromium).

Quality gates:

```bash
uv run ruff check . && uv run ruff format --check .
uv run mypy --strict backend
uv run pytest -v
uv run coverage report --fail-under=100 --include="backend/app/rules/*,backend/app/clustering/*,backend/app/classifier/*,backend/app/executor/*,backend/app/api/*,backend/app/pipeline.py"
(cd frontend && npm ci && npm run build && npx playwright install chromium && npm run test:e2e)
```

## License

MIT
