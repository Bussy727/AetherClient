#!/usr/bin/env python3
"""Pre-publish audit: fails (exit 1) if a file that Git would include contains a Riot API key, a Fernet-encrypted
secret, a private key or a webhook, or if a known local-data file is not ignored.

    python scripts/audit_secrets.py

Findings are printed MASKED (never the secret itself). Placeholders such as RGAPI-xxxxxxxx-xxxx-... are fine."""
import fnmatch
import os
import re
import subprocess
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
TEXT_EXT = {".py", ".js", ".mjs", ".json", ".md", ".txt", ".html", ".css", ".bat", ".toml", ".yml", ".yaml", ".cfg", ".ini", ".log", ""}
PATTERNS = [
    ("Riot API key", re.compile(r"RGAPI-[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")),
    ("Fernet token (cifrado con semilla pública = no es secreto)", re.compile(r"gAAAAA[A-Za-z0-9_\-=]{60,}")),
    ("Token AE1 de securebox (cifrado local)", re.compile(r"AE1\.[A-Za-z0-9_\-=]{60,}")),
    ("Private key block", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")),
    ("Discord webhook", re.compile(r"https://(?:ptb\.|canary\.)?discord(?:app)?\.com/api/webhooks/\d+/[\w-]+")),
    ("Bearer/JWT token", re.compile(r"\bBearer\s+eyJ[A-Za-z0-9_\-]{20,}")),
]
MUST_BE_IGNORED = ["accounts.enc", "accounts.json", "riot_api_config.json", "mobile_tokens.json", "settings.json",
                   "tracker_cache.json", "autologger.log", ".env", "_backup_x/file.py", "dist/app.exe", "build/x"]
SKIP_DIRS = {".git", "node_modules", "__pycache__"}


def load_ignore():
    pats = []
    try:
        with open(os.path.join(ROOT, ".gitignore"), encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and not line.startswith("!"):
                    pats.append(line)
    except OSError:
        pass
    return pats


def is_ignored(rel, pats):
    rel = rel.replace("\\", "/")
    parts = rel.split("/")
    for p in pats:
        p = p.rstrip("/") if p.endswith("/") else p
        dir_only = False
        if p.startswith("/"):
            p = p[1:]
        if any(fnmatch.fnmatch(seg, p) for seg in parts[:-1]):
            return True
        if fnmatch.fnmatch(parts[-1], p) or fnmatch.fnmatch(rel, p) or rel.startswith(p + "/"):
            return True
    return False


def candidate_files(pats):
    try:
        out = subprocess.run(["git", "-C", ROOT, "ls-files", "-co", "--exclude-standard"], capture_output=True,
                             text=True, check=True).stdout.splitlines()
        return [f for f in out if os.path.isfile(os.path.join(ROOT, f))], "git"
    except Exception:
        files = []
        for base, dirs, names in os.walk(ROOT):
            dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
            for n in names:
                rel = os.path.relpath(os.path.join(base, n), ROOT)
                if not is_ignored(rel, pats):
                    files.append(rel)
        return files, ".gitignore (sin git)"


def mask(s):
    return s[:6] + "…" + "*" * 6 + f" (len {len(s)})"


def main():
    pats = load_ignore()
    problems = []
    for probe in MUST_BE_IGNORED:
        if not is_ignored(probe, pats):
            problems.append(f".gitignore NO cubre: {probe}")
    files, how = candidate_files(pats)
    for rel in files:
        if os.path.splitext(rel)[1].lower() not in TEXT_EXT:
            continue
        path = os.path.join(ROOT, rel)
        try:
            if os.path.getsize(path) > 8_000_000:
                continue
            text = open(path, encoding="utf-8", errors="ignore").read()
        except OSError:
            continue
        for label, rx in PATTERNS:
            for m in rx.finditer(text):
                line = text.count("\n", 0, m.start()) + 1
                problems.append(f"{rel}:{line}: {label}: {mask(m.group(0))}")
    print(f"Archivos analizados: {len(files)} (lista por {how})")
    if problems:
        print("\nPROBLEMAS:")
        for p in problems:
            print("  -", p)
        print("\nNo publiques hasta resolverlos (y revoca/regenera cualquier clave que haya estado en un archivo).")
        return 1
    print("OK: sin claves RGAPI, tokens cifrados ni secretos en los archivos publicables; .gitignore cubre los datos locales.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
