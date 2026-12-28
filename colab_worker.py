"""Runs on the rented Colab machine: starts the jobs this PC sends, several at a time, and reports through small files.
It ends when it is told to, or when the PC has been silent too long; the cell that started it then gives the machine back."""

import collections
import glob
import hashlib
import json
import os
import re
import signal
import subprocess
import time
import zipfile

HOME, PIECE = "/content/pool", 8 * 2**20
PACKED = (".png", ".jpg", ".jpeg", ".webp", ".mp4", ".mkv", ".mov", ".webm", ".flac", ".mp3", ".ogg", ".zip", ".gz", ".exr", ".glb")
jobs, busy, born, rule = {}, collections.deque(maxlen=20), time.time(), {}


def progress_in(text):
    """How much a program says it has done, 0 to 1, from the end of its log: the last '45%' or 'frame 45/100'. None when it says nothing."""
    found = [(m.end(), float(m[1]) / 100) for m in re.finditer(r"(?<![\d.])(\d{1,3}(?:\.\d+)?)\s?%", text)]
    counted = r"(?:frames?|fra|shots?|steps?|clips?|samples?|images?)\W{0,3}(\d+)\s*(?:/|of)\s*(\d+)"
    found += [(m.end(), int(m[1]) / int(m[2])) for m in re.finditer(counted, text, re.I) if int(m[2])]
    found = [f for f in found if 0 <= f[1] <= 1]
    return max(found)[1] if found else None


def may_start(line, running, busy, total, busy_below, now, patience=1200):
    """Which job of the line starts now (its number, or None). line and running: dicts with id, vram (MB), light, asked. Memory that a job
    asked for stays its own; a second full render starts only when the card has computing power left (`busy` = percent in the last minute,
    None = not known yet). A job without room is passed by smaller ones for 20 minutes, not for ever."""
    free = total - sum(j["vram"] for j in running)
    for j in line:
        room = j["vram"] <= free or not running
        turn = j["light"] or all(o["light"] for o in running) or (busy is not None and busy < busy_below)
        if room and turn:
            return j["id"]
        if now - j["asked"] > patience:
            return None
    return None


def new_files(folder, saved, now, ended):
    """[(path, size, time)] of the finished files that have not gone home yet. While the job runs, a file counts as finished when nobody has
    written to it for 20 seconds."""
    found = []
    walk = os.walk(folder) if os.path.isdir(folder) else [(os.path.dirname(folder), [], [os.path.basename(folder)] if os.path.exists(folder) else [])]
    for place, _, names in walk:
        for name in names:
            path = os.path.join(place, name)
            try:
                about = os.stat(path)
            except OSError:
                continue
            if saved.get(path) != [about.st_size, about.st_mtime] and (ended or now - about.st_mtime > 20):
                found.append((path, about.st_size, about.st_mtime))
    return sorted(found)


def card():
    try:
        ask = ["nvidia-smi", "--query-gpu=utilization.gpu,memory.used", "--format=csv,noheader,nounits"]
        return [float(x) for x in subprocess.run(ask, capture_output=True, text=True, timeout=20).stdout.split("\n")[0].split(",")]
    except Exception:
        return [0, 0]


def begin(id):
    base = f"{HOME}/jobs/{id}"
    about = json.load(open(f"{base}/go.json"))
    os.makedirs(f"{base}/work", exist_ok=True)
    saved = {}
    for name in ("send.zip", "carry.zip"):  # what an earlier try has already done lies on top of what was sent
        if os.path.exists(f"{base}/{name}"):
            with zipfile.ZipFile(f"{base}/{name}") as z:
                z.extractall(f"{base}/work")
                if name == "carry.zip":  # it is at home already
                    for path in (os.path.join(base, "work", n) for n in z.namelist() if not n.endswith("/")):
                        saved[path] = [os.stat(path).st_size, os.stat(path).st_mtime]
            os.remove(f"{base}/{name}")
    log = open(f"{base}/log.txt", "wb")
    environment = {**os.environ, "GPU_POOL_JOB": str(id), "GPU_POOL_TRY": str(about.get("try", 1))}
    more = dict(cwd=f"{base}/work", stdout=log, stderr=subprocess.STDOUT, start_new_session=True, env=environment)
    process = subprocess.Popen(["bash", "-c", about["command"]], **more)
    alone = not any(j["state"] == "running" for j in jobs.values())
    for j in jobs.values():
        if j["state"] == "running":
            j["alone"] = False
    jobs[id].update(process=process, about=about, started=time.time(), state="running", saved=saved, packed_at=time.time(), alone=alone)
    busy.clear()  # how busy the card is must be measured anew


def pack(id, ended):
    """Puts the finished files that are not at home yet into one more part. Returns True when there was something."""
    base, j, now = f"{HOME}/jobs/{id}", jobs[id], time.time()
    j["packed_at"] = now
    found = new_files(os.path.normpath(os.path.join(base, "work", j["about"]["fetch"])), j["saved"], now, ended)
    if not found:
        return False
    number, whole, pieces = len(j["parts"]), f"{base}/out.zip", []
    with zipfile.ZipFile(whole, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as z:
        for path, _, _ in found:
            kind = zipfile.ZIP_STORED if path.lower().endswith(PACKED) else zipfile.ZIP_DEFLATED
            z.write(path, os.path.relpath(path, os.path.join(base, "work")), kind)
    os.makedirs(f"{base}/out", exist_ok=True)
    with open(whole, "rb") as f:
        while piece := f.read(PIECE):
            with open(f"{base}/out/{number}_{len(pieces)}", "wb") as out:
                out.write(piece)
            pieces.append(hashlib.sha256(piece).hexdigest())
    os.remove(whole)
    j["parts"].append(pieces)
    j["saved"].update({path: [size, changed] for path, size, changed in found})
    return True


def stop(j):
    for sign in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(j["process"].pid, sign)
        except ProcessLookupError:
            return
        try:
            j["process"].wait(25)
            return
        except subprocess.TimeoutExpired:
            pass


def end_of(id, j):
    """Looks whether a running job has ended, was stopped or takes too long."""
    late = time.time() - j["started"] > j["about"]["longest"] * 60
    asked = os.path.exists(f"{HOME}/jobs/{id}/stop")
    if (late or asked) and j["process"].poll() is None:
        stop(j)
        j["trouble"] = "it took longer than allowed" if late else "stopped as asked"
    if j["process"].poll() is None:
        return False
    j["code"], j["ended"] = 124 if late else j["process"].returncode, time.time()
    try:
        pack(id, True)
    except Exception as trouble:
        j["trouble"], j["code"] = f"its results could not be packed: {trouble}"[:300], j["code"] or 125
    j["state"] = "ended"
    return True


def progress(id, j):
    about = j["about"]
    if about.get("done_files") and about.get("of"):
        return min(1.0, len(glob.glob(f"{HOME}/jobs/{id}/work/{about['done_files']}")) / about["of"])
    try:
        with open(f"{HOME}/jobs/{id}/log.txt", "rb") as f:
            f.seek(max(0, os.path.getsize(f.name) - 3000))
            return progress_in(f.read().decode("utf8", "replace"))
    except OSError:
        return None


def news(now):
    told = {}
    for id, j in jobs.items():
        minutes = ((j.get("ended") or time.time()) - j["started"]) / 60 if j["started"] else 0
        told[id] = dict(
            state=j["state"], code=j["code"], parts=j["parts"], minutes=minutes, trouble=j.get("trouble", ""), alone=j.get("alone", False)
        )
        told[id]["progress"] = progress(id, j) if j["state"] == "running" else None
    with open(f"{HOME}/news.part", "w") as f:
        f.write(json.dumps(dict(at=time.time(), busy=sum(busy) / len(busy) if len(busy) >= 15 else None, vram=now[1], jobs=told)))
    os.replace(f"{HOME}/news.part", f"{HOME}/news.json")


def silent_too_long():
    heard = max(born, os.path.getmtime(f"{HOME}/alive") if os.path.exists(f"{HOME}/alive") else 0)
    working = any(not os.path.exists(f"{HOME}/jobs/{id}/taken") for id in jobs)  # also results that are not at home yet are worth waiting for
    return time.time() - heard > (rule.get("silence_working", rule["silence_seconds"]) if working else rule["silence_seconds"])


def main():
    rule.update(json.load(open(f"{HOME}/rule.json")))
    while True:
        if os.path.exists(f"{HOME}/stop") or silent_too_long():
            [stop(j) for j in jobs.values() if j["state"] == "running"]
            break
        for id in sorted(os.listdir(f"{HOME}/jobs")):
            if id not in jobs and os.path.exists(f"{HOME}/jobs/{id}/go.json"):
                try:
                    go = json.load(open(f"{HOME}/jobs/{id}/go.json"))
                except ValueError:
                    continue  # it is still arriving; read again in the next round
                jobs[id] = dict(id=id, process=None, about=go, vram=go.get("vram", 0), light=go.get("light", True), asked=time.time())
                jobs[id].update(started=None, state="queued", code=None, parts=[], saved={})
        for id, j in jobs.items():
            if j["state"] == "queued" and os.path.exists(f"{HOME}/jobs/{id}/stop"):
                j.update(state="ended", code=130, trouble="stopped as asked")
        known = sum(busy) / len(busy) if len(busy) >= 15 else None
        in_state = lambda state: [j for j in jobs.values() if j["state"] == state]
        while id := may_start(in_state("queued"), in_state("running"), known, rule.get("total", 1e9), rule.get("busy_below", 60), time.time()):
            known = None
            try:
                begin(id)
            except Exception as trouble:
                jobs[id].update(state="ended", code=126, started=time.time(), trouble=str(trouble)[:300])
        for id, j in jobs.items():
            if j["state"] == "running" and not end_of(id, j) and j["about"].get("save_every"):
                if time.time() - j["packed_at"] > j["about"]["save_every"] * 60:
                    try:
                        pack(id, False)
                    except Exception as trouble:  # saving on the way is a help, not a duty; the end packs everything that is missing
                        print("saving on the way failed:", trouble, flush=True)
        now = card()
        busy.append(now[0])
        news(now)
        time.sleep(3)


if __name__ == "__main__":
    main()
