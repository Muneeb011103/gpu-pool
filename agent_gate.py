"""A gate for AI agents (a PreToolUse hook of Claude Code). An agent that is about to start a renderer directly, or nvidia-smi, gets a short
answer that says how to do it through the queue. Everything else passes at once, and any fault in here lets the command pass."""

import json
import re
import sys

QUEUE = "Several projects share this PC's card and memory, so this goes through the queue: gpu-pool run --vram <GB> --ram <GB> --minutes <n> -- {}"
LOOK = "nvidia-smi wakes the sleeping card, which with little free memory can crash this PC. Use `gpu-pool status` (or `gpu-pool status --json`)"


def verdict(command):
    """The reason to stop this shell command, or None."""
    text = re.sub(r"<<-?\s*(['\"]?)(\w+)\1.*?^\s*\2\s*$", "", command, flags=re.S | re.M)  # the text of a file that is being written
    text = re.sub(r"@(['\"])\r?\n.*?\r?\n\1@", "", text, flags=re.S)
    if "gpu-pool: direct" in text:
        return None  # the owner's way out: a comment in the command
    for part in re.split(r"&&|\|\||[;\n|]", text):
        words = re.sub(r"^\s*(?:&\s*|\w+=\S*\s+|(?:timeout|time|nohup|start)\s+(?:-\S+\s+|\d+\w?\s+)*)*", "", part).strip()
        first = re.match(r"\"([^\"]+)\"|'([^']+)'|(\S+)", words)
        if not first:
            continue
        name = re.split(r"[\\/]", next(g for g in first.groups() if g))[-1].lower().removesuffix(".exe")
        if name == "nvidia-smi":
            return LOOK
        if re.fullmatch(r"blender([-_ ]?\d[\d.]*)?", name) and re.search(r"\s(-b|--background|-P|--python|-f|-a)\b", words):
            return QUEUE.format("blender ...")
    return None


def change_settings(file, add):
    """Puts the gate into the settings of Claude Code, or takes it out again. Everything else in the file stays; the old file is kept beside it."""
    import os
    import shutil
    import time
    from pathlib import Path

    file, me = Path(file), Path(__file__).resolve()
    if not file.exists():
        return f"not found: {file}"
    raw = file.read_bytes().decode("utf8")
    old = json.loads(raw)
    new = json.loads(json.dumps(old))
    gates = new.setdefault("hooks", {}).setdefault("PreToolUse", [])
    gates[:] = [g for g in gates if not any(me.name in h.get("command", "") for h in g.get("hooks", []))]
    if add:
        python = Path(sys.executable).with_name("python.exe").as_posix()
        gates.append(dict(matcher="Bash|PowerShell", hooks=[dict(type="command", command=f'"{python}" -I -S "{me.as_posix()}"', timeout=10)]))
    if new == old:
        return f"nothing to change: {file}"
    shutil.copy2(file, file.with_name(f"{file.name}.before_gpu_pool_{time.strftime('%Y%m%d_%H%M%S')}"))
    part = file.with_name(f"{file.name}.part")
    text = json.dumps(new, indent=2, ensure_ascii=False) + ("\n" if raw.endswith("\n") else "")
    part.write_bytes((text.replace("\n", "\r\n") if "\r\n" in raw else text).encode("utf8"))
    os.replace(part, file)
    return f"{'added to' if add else 'removed from'} {file}"


if __name__ == "__main__":
    if sys.argv[1:2] in (["install"], ["remove"]):
        for name in sys.argv[2:]:
            print(change_settings(name, sys.argv[1] == "install"))
        sys.exit(0)
    try:
        asked = json.load(sys.stdin)
        why = verdict(asked.get("tool_input", {}).get("command", "")) if asked.get("tool_name") in ("Bash", "PowerShell") else None
    except Exception:
        why = None
    if why:
        print(json.dumps(dict(hookSpecificOutput=dict(hookEventName="PreToolUse", permissionDecision="deny", permissionDecisionReason=why))))
