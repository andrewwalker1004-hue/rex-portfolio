# Rex: a personal AI assistant I build and run in production

**Andrew Walker** · Software Engineering student, graduating May 2027

Rex is my own AI assistant. It runs 24/7 on a Linux server, I talk to it from an iPhone, Apple Watch and desktop app, and it does real work for me: it routes requests with Claude tool calling, runs scheduled briefings and workflows, finds jobs that match me and prepares the applications, and asks my approval before anything risky happens.

The Rex codebase is private because it holds my personal data. This repo is a write-up of how it's built, the engineering problems I've had to solve, and [hand-picked code samples](samples/) from the real system.

| | |
|---|---|
| Backend | Python, Flask, gunicorn + gevent, SQLite (WAL), ~117k lines across 43 route modules and 169 services |
| Clients | SwiftUI iOS + watchOS app (~63k lines), React 19 + Vite + Electron desktop app, Python wake-word voice client |
| AI | Claude (Anthropic API) for routing, conversation, agents and vision; Whisper for speech-to-text |
| Infra | Ubuntu VPS, nginx, systemd (two processes), nightly encrypted off-site backups, fail2ban + ufw |
| Quality | ~1,250 automated tests, secret-scanning pre-commit hook, every deploy checked against `main` |

## Architecture

```mermaid
flowchart LR
    subgraph Clients
        iOS[iPhone + Watch<br/>SwiftUI]
        Desk[Desktop<br/>React + Electron]
        Voice[Wake-word<br/>voice client]
    end
    subgraph VPS[Linux server]
        NGX[nginx<br/>TLS + security headers]
        subgraph Web[rex.service · REX_ROLE=web]
            API[Flask routes<br/>auth gate]
            Router[Router<br/>regex fast paths → Claude tool calling]
            Light[Light ticker<br/>phone calls · task sweep]
        end
        subgraph Worker[rex-worker.service · REX_ROLE=worker]
            Sched[Scheduler<br/>briefings · workflows · pipelines · scans]
        end
        DB[(SQLite WAL<br/>shared state)]
    end
    Claude[Claude API]
    Ext[Twilio · Gmail · Shopify ·<br/>job boards · TikTok]
    Backup[(Encrypted off-site<br/>backups)]

    iOS & Desk & Voice --> NGX --> API --> Router
    Router --> Claude
    API --> DB
    Light --> DB
    Sched --> DB
    Sched --> Claude
    Sched --> Ext
    DB -. nightly, age-encrypted .-> Backup
```

A request goes through a regex fast path first, then falls back to Claude with per-domain tool definitions. The router returns structured actions, a dispatcher executes them against the services, and the services persist to SQLite. Anything with side effects that runs unattended goes through an **approval gate**: the step waits in a queue until I approve or reject it in the app.

## Engineering stories

These are real problems from Rex, each with what I measured, what I changed and what happened.

### 1. A paying customer could get nothing
Rex sells digital downloads through a Shopify webhook. While auditing it I found three ways a paid order could go wrong:
- **Partial failure looked like success.** If one line item failed, the handler still returned `200`, so Shopify never retried.
- **Redeliveries were skipped.** The "already processed?" check was per *order*, so after a half-finished first attempt every redelivery was skipped.
- **Concurrent deliveries could double-issue.** Two deliveries arriving together could both pass the check and issue two download links.

**Fix:** one row per *line item*, enforced by a unique index; `INSERT OR IGNORE`; an atomic "claim" so only one delivery can issue a link; a non-2xx response when any item fails, so Shopify retries just the unfinished part; and money stored as integer cents instead of floats. Tests cover redelivery, partial failure, concurrent delivery and stale claims.
→ [`samples/idempotent_payments/`](samples/idempotent_payments/)

### 2. One feature was 99% of the AI bill
I couldn't control costs I couldn't see, so I put a metering wrapper around the one place Rex creates its Claude client. Every call is recorded with its model, caller, tokens and estimated cost, and there's a daily budget: background jobs stop at the budget, everything stops at a hard cap, and I get an alert at 80%.

The ledger showed one feature (an automated clip reviewer sending 8 video frames to a mid-tier model) was **~99% of spend: $5.52 in a day**, and about 3 in 4 of those reviews ended with "wrong game". I added a pre-screen on the cheapest model that looks at 3 frames and answers *yes / no / unsure*, and only a confident "no" skips the full review. The first live rejection cost **$0.0001 instead of ~$0.014**, roughly 140× cheaper, without dropping good clips.
→ [`samples/llm_spend_cap/`](samples/llm_spend_cap/)

### 3. Splitting one process into two without breaking hidden state
Rex ran everything (HTTP plus about 25 background jobs) in a single gevent worker, so one slow or CPU-heavy job could freeze the whole API. Moving the jobs to a separate process was the easy part. The hard part was finding everything that quietly relied on **sharing memory**:
- **Proactive messages:** Rex's "speak up unprompted" queue was an in-memory deque, so messages from the worker would never reach the clients polling the web process. I moved it to SQLite.
- **Phone alerts:** live-call state lives where Twilio's webhooks land, so the worker queues alerts in the database and the web process dials.
- **Job applications:** the auto-apply queue used a thread lock, which only protects one process. Running it in both could submit the same application twice, so it stays on the web side.
- **Task recovery:** a restart-recovery sweep decided tasks were "orphaned" by checking an in-memory set, so in the worker it would have re-run every task started from the API.

Each job now runs in exactly one place, chosen by a `REX_ROLE` environment variable; unset, it's one process exactly as before, which makes rollback a one-liner.
→ [`samples/worker_split/`](samples/worker_split/)

### 4. A path from the web app's user to root
Root ran the nightly backup from cron, but the script lived in a folder the web app's service account could write to. It also `source`d a config file that account owned, so anything written there ran **as root**. And it wrote as root into directories that account controlled, so a planted symlink could redirect root's writes anywhere. The fix:
- **Root-owned copy:** cron now runs a root-owned copy of the script from `/usr/local/sbin`.
- **No code execution:** it reads only two settings from that file, as plain values.
- **Root-only storage:** archives live in a root-only directory.
- **Symlink-safe writes:** the status file is written with `mkstemp` plus an atomic rename, which replaces a symlink instead of following it.

While I was there I made sure backups include the encryption keys the database depends on, encrypted to a key only my laptop holds, and copied off the server every night. I also tested a full restore before changing anything.
→ [`samples/backup_hardening/`](samples/backup_hardening/)

### 5. Job matching that actually matches
Rex pulls about 40 new postings a day from several job sources. Of 274 "matches", most weren't entry-level software roles. Broad titles like "Engineer I" matched "Lead Structural Engineer 1 – Nuclear" and "Roadway Engineer I". I added a whole-word seniority, clearance and discipline filter (stored as a user preference), plus a rule that a match resting on a generic title must show a software signal in the job's own title. I simulated it on the live data first, then shipped it: **274 → 112, all software/AI roles**, and the live result matched the simulation exactly.

### 6. Asking the right questions
Auto-applying is only useful if Rex knows the answers applications ask for, and it must never guess. I built a guided questionnaire: 22 questions in 6 sections, each with a declared answer format (yes/no, multiple choice, dropdown, month, link, number, text) that the server validates. The iOS app asks them one at a time with the right control for each, and auto-apply refuses to switch on until the required ones are answered.
→ [`samples/answer_guide/`](samples/answer_guide/)

| | | |
|---|---|---|
| ![Overview](docs/screenshots/overview.png) | ![Multiple choice](docs/screenshots/question-choice.png) | ![Yes / No](docs/screenshots/question-yesno.png) |

### Smaller ones worth mentioning
- **Timezones:** the server clock is UTC, so the "8 AM" briefing was firing at 3–4 AM. Clock-time schedules now use local time, while interval jobs stay in UTC because that's how their timestamps are stored.
- **Monitoring:** nothing told me when Rex was down, because its health checks ran inside Rex. Now an external dead-man's switch alerts me when the pings stop, and the worker's ping also checks the web process is answering. → [`samples/dead_mans_switch/`](samples/dead_mans_switch/)
- **Secrets in git:** a pre-commit hook blocks staged API keys and tokens, and shows them masked. Reviewing the repo before its first commit caught a backup encryption key and a live app secret. → [`samples/secret_scanning/`](samples/secret_scanning/)
- **The local environment:** my local virtualenv was silently running a different, much newer AI SDK than production, which made local results misleading. I rebuilt it from the production lockfile.

## How I work
- **AI pair programming.** I build Rex with an AI coding assistant (Claude Code). I decide what to build and how it should be designed, I review every change, and nothing is "done" until I've verified it on the real server. The stories above are mostly about finding problems the first version didn't handle.
- **Measure before changing.** I check the spend ledger, simulate a filter on live data, or test a restore before I touch anything.
- **Every change ships the same way.** A feature branch and PR, the full test suite, a deploy script that refuses to run if the server has drifted from `main`, then checks on the server.
- **Unattended things are safe by default.** There's an approval gate for side effects, budgets for AI spend, and trading in Rex is paper-only.

## About the code samples
The files in [`samples/`](samples/) are copied from the private Rex codebase and lightly edited for reading on their own (personal details removed). They import other parts of Rex, so they aren't meant to run standalone. Each folder pairs with a story above.

© Andrew Walker. Shared for portfolio review; all rights reserved.
