#!/usr/bin/env python3
"""
secret_scan.py — block commits that contain secrets (REX-481).

Used as a git pre-commit hook in both Rex repos (install with
scripts/install_hooks.sh). Scans the STAGED version of each staged file and
refuses the commit if it finds an API key, token, private key or similar.
Matches are printed masked, so the secret itself never lands in a terminal
log.

    python3 scripts/secret_scan.py            # scan staged files (hook mode)
    python3 scripts/secret_scan.py --all      # scan every tracked file

False positive? Fix the line (e.g. read the value from .env) or, if it's
truly not a secret, add "secret-scan: allow" in a comment on that line.
"""
import re
import subprocess
import sys

PATTERNS = {
    "Anthropic key": r"sk-ant-[A-Za-z0-9_\-]{20,}",
    "OpenAI key": r"sk-(?!ant-)(proj-)?[A-Za-z0-9_\-]{32,}",
    "AWS key": r"AKIA[0-9A-Z]{16}",
    "GitHub token": r"(ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,}",
    "Slack token": r"xox[abposr]-[A-Za-z0-9-]{10,}",
    "Google API key": r"AIza[0-9A-Za-z_\-]{35}",
    "Google OAuth secret": r"GOCSPX-[A-Za-z0-9_\-]{20,}",
    "Shopify secret": r"shp(at|ss|ca|pa)_[a-fA-F0-9]{32}",
    "Stripe live key": r"(sk|rk)_live_[A-Za-z0-9]{20,}",
    "Telegram bot token": r"\b\d{8,10}:AA[A-Za-z0-9_\-]{33}\b",
    "Twilio API key": r"\bSK[a-f0-9]{32}\b",
    "Private key": r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
    "JWT": r"eyJ[A-Za-z0-9_\-]{15,}\.eyJ[A-Za-z0-9_\-]{15,}\.[A-Za-z0-9_\-]{10,}",
    "ElevenLabs key": r"\bsk_[a-f0-9]{40,}\b",
    "Healthcheck ping URL": r"hc-ping\.com/[0-9a-f\-]{36}",
    "Hard-coded secret": (
        r"(?i)\b[A-Z0-9_]*(SECRET|TOKEN|PASSWORD|PASSWD|API_KEY|AUTH_KEY|PRIVATE_KEY|ACCESS_KEY|DATA_KEY)"
        r"[A-Z0-9_]*\s*[:=]\s*[\"']([A-Za-z0-9+/=_\-\.]{16,})[\"']"
    ),
}
# Obvious placeholders and test fixtures.
PLACEHOLDER = re.compile(
    r"(?i)(example|placeholder|your[_-]|xxxx|test|dummy|fake|abcdef|changeme|\.\.\.|<|REDACTED|0000000)"
)
# Files that must never be committed, whatever they contain.
BLOCKED_NAMES = re.compile(
    r"(^|/)(\.env(\..+)?|.*\.(pem|key|p8|p12|pfx|mobileprovision|db|db-wal|db-shm|sqlite3?)|"
    r".*key.*\.txt|.*credentials.*\.json|.*token.*\.json|id_(rsa|ed25519).*)$"
)
ALLOWED_NAMES = re.compile(r"(^|/)\.env(\..+)?\.example$")


def _git(*args):
    return subprocess.run(["git", *args], capture_output=True, text=True, check=True).stdout


def _files(scan_all):
    if scan_all:
        return [f for f in _git("ls-files").splitlines() if f]
    return [f for f in _git("diff", "--cached", "--name-only", "--diff-filter=ACMR").splitlines() if f]


def _content(path, scan_all):
    try:
        if scan_all:
            return open(path, encoding="utf-8", errors="ignore").read()
        return subprocess.run(["git", "show", f":{path}"], capture_output=True, check=True).stdout.decode(
            "utf-8", "ignore"
        )
    except (OSError, subprocess.CalledProcessError):
        return ""


def main():
    scan_all = "--all" in sys.argv
    problems = []
    for path in _files(scan_all):
        if BLOCKED_NAMES.search(path) and not ALLOWED_NAMES.search(path):
            problems.append(f"{path}: this kind of file must not be committed (add it to .gitignore)")
            continue
        for lineno, line in enumerate(_content(path, scan_all).split("\n"), 1):
            if "secret-scan: allow" in line:
                continue
            for name, pattern in PATTERNS.items():
                for m in re.finditer(pattern, line):
                    if PLACEHOLDER.search(m.group(0)):
                        continue
                    if name == "Hard-coded secret" and PLACEHOLDER.search(line):
                        continue
                    masked = m.group(0)[:6] + f"… ({len(m.group(0))} chars)"
                    problems.append(f"{path}:{lineno}: {name}: {masked}")
    if problems:
        print("secret_scan: commit blocked, possible secrets found:\n", file=sys.stderr)
        for p in problems:
            print("  " + p, file=sys.stderr)
        print("\nMove the value into .env (never committed) and read it with os.getenv / config.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
