# Code samples

Copied from the private Rex codebase and lightly edited (personal details removed). They import other Rex modules, so they aren't meant to run on their own.

| Folder | What it shows |
|---|---|
| [`idempotent_payments/`](idempotent_payments/) | Exactly-once fulfilment of a paid order under webhook redelivery and concurrency: unique index, atomic claim, integer cents. |
| [`llm_spend_cap/`](llm_spend_cap/) | A metering wrapper around the Anthropic client: per-call cost ledger, daily budget and hard cap, alerts. Includes its tests. |
| [`worker_split/`](worker_split/) | Running one codebase as a web process and a worker process, and deciding which jobs belong where. Includes the systemd unit. |
| [`backup_hardening/`](backup_hardening/) | A root cron job that can't be hijacked by the web app's user; age-encrypted off-site backups; SSH and nginx hardening. |
| [`answer_guide/`](answer_guide/) | A typed questionnaire with server-side validation per answer format, and a readiness gate. Includes its tests. |
| [`dead_mans_switch/`](dead_mans_switch/) | An external heartbeat that fails open and checks both processes. |
| [`secret_scanning/`](secret_scanning/) | A pre-commit hook that blocks staged secrets and prints them masked. |
