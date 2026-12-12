#!/usr/bin/env python3
"""Run an upload-doctor reply ("fix N" / "skip N") straight from Telegram.

The Hermes plugin `upload-doctor-commands` starts this script, detached, when
Erik sends exactly "fix N" or "skip N". The AI model is not involved, so a
fresh Hermes session can no longer swallow the command (incident #14,
2026-12-12). The result goes to Telegram through autofix.notify.

    venv/bin/python doctor_cmd.py fix 14
    venv/bin/python doctor_cmd.py skip 14
"""
import subprocess
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))
import autofix  # noqa: E402

PY = str(SCRIPT_DIR / "venv" / "bin" / "python")


def main():
    if len(sys.argv) != 3 or sys.argv[1] not in ("fix", "skip") or not sys.argv[2].isdigit():
        sys.exit(__doc__)
    verb, n = sys.argv[1], sys.argv[2]
    if not (autofix.inc_dir(n) / "incident.json").exists():
        autofix.notify(f"🩺 There is no incident #{n}.")
        return 1
    if verb == "skip":
        r = subprocess.run([PY, "autofix.py", "skip", n], cwd=SCRIPT_DIR, capture_output=True, text=True)
        autofix.notify("🩺 " + ((r.stdout or r.stderr).strip() or f"skip {n}: rc={r.returncode}"))
        return r.returncode
    autofix.notify(f"🩺 Applying #{n}… the result follows here.")
    log = autofix.inc_dir(n) / "apply.log"
    with open(log, "a") as fh:
        r = subprocess.run([PY, "autofix.py", "apply", n], cwd=SCRIPT_DIR, stdout=fh, stderr=subprocess.STDOUT)
    if r.returncode:
        # cmd_apply notifies on every failure path it knows about; this covers a crash.
        tail = log.read_text()[-300:].strip()
        last = tail.splitlines()[-1] if tail else ""
        if "can't be applied" in last:  # cmd_apply only prints this one in the foreground
            autofix.notify(f"🩺 {last}")
        elif "Traceback" in tail:
            autofix.notify(f"🩺 #{n}: apply crashed (rc={r.returncode}). Log: {log}\n{tail}")
    return r.returncode


if __name__ == "__main__":
    sys.exit(main())
