"""gpu-pool: one queue for the graphics card, the memory and Google Colab, for every project and every agent on this PC.

  gpu-pool run    --vram 4 [--ram 2] [--minutes 20] [--light] [--name x] -- <command>     wait for a place, run, give the place back; ends with the command's own code
  gpu-pool submit (same words)                                                             the same, but goes on by itself, also after a crash of the PC; prints the number
  gpu-pool wait   <number> [--for 50]                                                      sleep until it has ended (or 50 minutes are over); prints only the result
  gpu-pool status [--json] | live | list | log <number> | cancel <number> | first <number> | again <number>
  gpu-pool colab  [close]                                                                  units left and machines open; `close` ends every rented machine
  gpu-pool doctor | crashes                                                                is everything set up well; what happened before each crash of the PC

--vram and --ram are GB; --vram 0 is work for the processor only (--cores 4). --light is for short or small work that does not fill the card (one still, a
layout check, a small model). --can-resume says that the job goes on where it stopped when its result folder is still there. --once: never start it a second time.
--done-files "out/*.png" --of 240 shows how far it is. For Colab add --colab "<linux command>" --send <file or folder>... --fetch <folder> [--cards L4,T4]; with
both a local command and --colab the pool takes the better place. A job that uses more than it asked for is watched, and next time the pool asks for the real need."""

import csv
import io
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import blackbox
import guard
import measure
import pressure
import rules
import runner
from runner import say
from store import ENDED, GUARD, HOME, LOGS, PYTHON, STATE, Store, settings, signature

NUMBERS, TEXTS = (
    ("--vram", "--ram", "--minutes", "--longest", "--for", "--cores", "--of"),
    ("--name", "--project", "--colab", "--cards", "--fetch", "--cwd", "--done-files"),
)
FLAGS = ("--light", "--first", "--can-resume", "--once", "--json")
KEPT_ENVIRONMENT = (
    "PATH",
    "PYTHONPATH",
    "VIRTUAL_ENV",
    "CONDA_PREFIX",
    "CUDA_VISIBLE_DEVICES",
    "BLENDER_USER_RESOURCES",
)  # for a start after a crash; never keys or passwords


def options(words):
    """Splits our own words from the command after `--`."""
    own, command = (words[: words.index("--")], words[words.index("--") + 1 :]) if "--" in words else (words, [])
    o = dict(vram=None, ram=1.5, minutes=None, name=None, project=None, cwd=os.getcwd(), light=False, first=False, can_resume=False, once=False)
    o.update(cards=None, colab=None, send=[], fetch=None, longest=None, cores=None, done_files=None, of=None, json=False, left=[])
    own = list(own)
    while own:
        w = own.pop(0)
        k = w.lstrip("-").replace("-", "_")
        if w in FLAGS:
            o[k] = True
        elif w == "--send":
            while own and not own[0].startswith("--"):
                o["send"].append(str(Path(own.pop(0)).resolve()))
        elif w in NUMBERS + TEXTS:
            if not own:
                sys.exit(f"gpu-pool: a value is missing after {w}")
            v = own.pop(0)
            try:
                o[k] = float(v) if w in NUMBERS else v
            except ValueError:
                sys.exit(f"gpu-pool: {w} needs a number, not {v}")
        elif w.startswith("--"):
            sys.exit(f"gpu-pool: I do not know {w}\n\n{__doc__}")
        else:
            o["left"].append(w)
    return o, command


def about_job(o, command):
    if o["vram"] is None:
        sys.exit("gpu-pool: say how much card memory the job needs, for example --vram 4 (0 = processor only)")
    if min(o["vram"], o["ram"]) < 0:
        sys.exit("gpu-pool: memory cannot be less than nothing")
    if not command and not o["colab"]:
        sys.exit("gpu-pool: the command is missing; write it after --")
    if o["colab"] and not o["fetch"]:
        sys.exit("gpu-pool: --colab needs --fetch <folder>: the machine is deleted afterwards, so results must come home")
    missing = [p for p in o["send"] if not Path(p).exists()]
    if missing:
        sys.exit(f"gpu-pool: not found: {', '.join(missing)}")
    files = [f for p in o["send"] for f in ([Path(p)] if Path(p).is_file() else Path(p).rglob("*")) if f.is_file()]
    about = {k: o[k] for k in ("minutes", "longest", "light", "first", "can_resume", "once", "colab", "send", "fetch", "done_files")}
    about.update(command=command, cwd=str(Path(o["cwd"]).resolve()), vram=round(o["vram"] * 1024), ram=round(o["ram"] * 1024))
    about.update(cores=round(o["cores"] or (4 if o["vram"] == 0 else 1 if o["light"] else 2)), of=round(o["of"]) if o["of"] else None)
    about.update(cards=[c.strip().upper() for c in (o["cards"] or "").split(",") if c.strip()], signature=signature(command))
    about.update(megabytes=round(sum(f.stat().st_size for f in files) / 1e6), boot=measure.boot()[0])
    return about


def new_job(store, o, command, submitted=False):
    about, s = about_job(o, command), settings()
    name, project = o["name"] or Path((command or o["colab"].split())[0]).stem, o["project"] or Path(about["cwd"]).name
    if submitted:
        about.update(submitted=True, env={k: os.environ[k] for k in KEPT_ENVIRONMENT if k in os.environ})
    live = store.note("live")[0] or {**measure.ram(), "total": measure.Card.size()}
    before = store.learned(about["signature"], project)
    if before:  # what earlier runs of the same program really used counts more than a guess, but it only ever makes the place bigger
        for key, enough in (("vram", live["total"] - s["vram_reserve"]), ("ram", live["ram"] - s["windows_needs"])):
            seen = min(round(before[key] * 1.05), enough)
            if seen > about[key] and not (key == "vram" and not about["vram"]):
                say(
                    f"asked for {about[key] / 1024:.1f} GB ({key}), but the last {before['runs']} runs used up to {seen / 1024:.1f}; a place of that size is kept"
                )
                about[key] = seen
        about["commit"] = round(before["commit"] * 1.05)
        about["minutes"] = about["minutes"] or (before["minutes"] and round(before["minutes"], 1))
    if command and not about["colab"] and not rules.can_ever_run_here(about, live, s):
        there = f"the card has {live['total'] / 1024:.0f} GB and the PC {live['ram'] / 1024:.0f} GB of memory"
        sys.exit(f"gpu-pool: this can never fit; {there}. Use --colab, or make the job smaller")
    if about["colab"]:
        price_on_colab(store, about, command, s)
    me = measure.programs()[os.getpid()]
    return store.add(name, project, "waiting" if command else "for colab", os.getpid(), me["started"], about)


def price_on_colab(store, about, command, s):
    unknown = [c for c in about["cards"] if c not in s["colab"]["cards"]]
    if unknown:
        sys.exit(f"gpu-pool: I do not know the card {', '.join(unknown)}; there are {', '.join(s['colab']['cards'])}")
    allowed = rules.cards_for(about, (store.note("colab")[0] or {}).get("cards") or list(s["colab"]["cards"]))
    c = store.speeds(s)["colab"]
    card, minutes, units = rules.card_to_rent(about["vram"], about["minutes"] or 30, allowed, 1000, c, about["megabytes"])
    if card:
        say(
            f"alone on Colab it would take about {minutes:.0f} min and {units:.1f} units (on a {card})"
            + ("" if about["minutes"] else "; say --minutes for a better estimate")
        )
    elif not command:
        sys.exit(f"gpu-pool: {minutes}")


def inside_another(store, o, command):
    """A job that asks the pool again from inside its own place would wait for itself for ever. It runs in the place it already has."""
    outer = os.environ.get("GPU_POOL_JOB", "")
    job = store.get(int(outer)) if outer.isdigit() else None
    if not job or job["state"] != "running":
        return None
    if not command:
        sys.exit("gpu-pool: ask for Colab from outside of a running job")
    if (o["vram"] or 0) * 1024 > job["vram"] or o["ram"] * 1024 > job["ram"]:
        say(f"careful: number {outer}, in whose place this runs, asked for less than this step does; ask for the biggest step there")
    say(f"already inside number {outer}; runs in its place")
    return subprocess.run([shutil.which(command[0]) or command[0], *command[1:]], cwd=o["cwd"]).returncode


def submit(store, words):
    if os.environ.get("GPU_POOL_JOB", "").isdigit():
        sys.exit("gpu-pool: a running job cannot submit another one: it would end together with it. Use `gpu-pool run`, or submit from outside")
    before = store.db.execute("select max(id) from jobs").fetchone()[0] or 0
    log = LOGS / f"start_{os.getpid()}_{time.time():.0f}.log"
    process = guard.start_alone([PYTHON, "-X", "utf8", str(HOME / "gpu_pool.py"), "keep", *words], log)
    for _ in range(150):
        row = store.db.execute("select id from jobs where id>? and pid=?", (before, process.pid)).fetchone()
        if row:
            print(log.read_text("utf8", "replace").strip(), end="\n" if log.stat().st_size else "")
            return row[0]
        if process.poll() is not None:
            sys.exit(log.read_text("utf8", "replace").strip())
        time.sleep(0.2)
    sys.exit(f"gpu-pool: the job did not start; see {log}")


def again(store, id):
    a = store.get(id)
    if not a:
        sys.exit(f"gpu-pool: there is no number {id}")
    words = [
        "--name",
        a["name"],
        "--project",
        a["project"],
        "--cwd",
        a["cwd"],
        "--vram",
        str(a["vram"] / 1024),
        "--ram",
        str(a["ram"] / 1024),
        "--cores",
        str(a["cores"]),
    ]
    for key, word in (("minutes", "--minutes"), ("longest", "--longest"), ("done_files", "--done-files"), ("of", "--of")):
        words += [word, str(a[key])] if a.get(key) else []
    words += [word for key, word in (("light", "--light"), ("can_resume", "--can-resume"), ("once", "--once")) if a[key]]
    words += ["--cards", ",".join(a["cards"])] if a["cards"] else []
    words += ["--colab", a["colab"], "--fetch", a["fetch"], "--send", *a["send"]] if a["colab"] else []
    return submit(store, words + (["--", *a["command"]] if a["command"] else []))


def log_of(id):
    return LOGS / f"job_{id}.log"


def result(store, id, lines=6):
    j = store.get(id)
    text = log_of(id).read_text("utf8", "replace").strip().split("\n")[-lines:] if log_of(id).exists() else []
    print("\n".join(line[:300] for line in text))
    took = f", {(j['ended'] - j['started']) / 60:.1f} min" if j["ended"] and j["started"] else ""
    say(
        f"number {id} ({j['name']}) {j['state']}"
        + (f", code {j['code']}" if j["code"] is not None else "")
        + took
        + (f": {j['why']}" if j["why"] else "")
    )


def wait(store, ids, minutes):
    end, left, code, sight = time.time() + minutes * 60 if minutes else None, list(ids), 0, runner.Sight(store)
    while left:
        for id in list(left):
            j = store.get(id)
            if not j:
                sys.exit(f"gpu-pool: there is no number {id}")
            if j["state"] in ENDED:
                left.remove(id)
                result(store, id)
                code = code or (j["code"] if j["code"] is not None else 1)
        if left and end and time.time() > end:
            for id in left:
                j = store.get(id)
                done = f", {j['progress']:.0%} done" if j["progress"] else ""
                say(f"number {id} is not finished yet ({j['state']}{done}{': ' + j['why'] if j['why'] else ''})")
            return 75
        if left:
            sight.now()  # keeps the guard alive, which looks after jobs whose process died
            time.sleep(5)
    return code


def bar(part, whole, width=30):
    n = round(width * max(0, min(1, part / max(whole, 1))))
    return "█" * n + "░" * (width - n)


def seen(store):
    """What the guard saw last; when there is none yet, it is started and waited for."""
    sight, until = runner.Sight(store), time.time() + 40
    while time.time() < until:
        live = sight.now()
        if live:
            live.setdefault("level", pressure.level(live, settings()))  # measured here, because the guard has nothing to tell yet
            return live
        time.sleep(0.5)
    sys.exit("gpu-pool: the card and the memory cannot be measured; see state/logs/guard.log")


def since(t):
    return f"{(time.time() - t) / 60:.0f} min" if time.time() - t < 6000 else f"{(time.time() - t) / 3600:.1f} h"


def picture(store, wide=True):
    """Everything about the card, the memory and the queue on one page. Reads only what the guard has measured, so it can never wake the card."""
    s, live = settings(), seen(store)
    running, waiting, away = store.those("running"), store.those("waiting", "for colab"), store.those("on colab")
    promised, all_promises = live["commit"] - live["commit_free"], live["commit"] + live["commit_room"]
    words = ("", "   low: new jobs wait", "   SHORT: jobs are held still", "   ALMOST NONE LEFT")[live["level"]]
    out = [f"gpu-pool   {time.strftime('%H:%M:%S')}", ""]
    out.append(
        f"card memory  {bar(live['used'], live['total'])} {live['used'] / 1024:4.1f} of {live['total'] / 1024:.0f} GB   "
        + ("asleep" if live["asleep"] else f"busy {live['busy']}%   {live['hot']} C")
    )
    out.append(
        f"PC memory    {bar(live['ram'] - live['ram_free'], live['ram'])} {(live['ram'] - live['ram_free']) / 1024:4.1f} of {live['ram'] / 1024:.0f} GB   free {live['ram_free'] / 1024:.1f} GB{words}"
    )
    out.append(f"with page file {bar(promised, all_promises, 28)} {promised / 1024:4.1f} of {all_promises / 1024:.0f} GB promised")
    alarm = (
        "   ALARM: a program leaves memory behind; only a restart of the PC gives it back"
        if live["locked"] > 0.75 * s["locked_limit"]
        else "   (normal)"
    )
    if live.get("settling"):
        out.append(f"the PC has come back from a crash: heavy work starts again in {live['settling']:.0f} min")
    out += [f"locked by drivers: {live['locked'] / 1024:.1f} GB{alarm}", "", "running on this PC"]
    for j in running:
        kind = "HELD" if j["frozen"] else "light" if j["light"] else "render" if j["vram"] else "cpu"
        done = f", {j['progress']:.0%} done" if j["progress"] else ""
        card = f"card {j['vram_now'] / 1024:.1f} of {j['vram'] / 1024:.1f}, " if j["vram"] else ""
        out.append(
            f"  {j['id']:>5} {j['project'][:16]:16} {j['name'][:26]:26} {kind:6} {card}memory {j['ram_now'] / 1024:.1f} of {j['ram'] / 1024:.1f} GB asked, {since(j['started'])}{done}"
        )
    outside = live["used"] - sum(j["vram_now"] for j in running)
    if outside > 300:
        out.append(f"        programs outside of the pool use {outside / 1024:.1f} GB of the card")
    if not running and outside <= 300:
        out.append("        nothing")
    order = rules.in_order(waiting, store.used_by_project(time.time()), time.time(), s["patience"])
    out += ["", f"waiting: {len(waiting)}"]
    out += [
        f"  {j['id']:>5} {j['project'][:16]:16} {j['name'][:26]:26} {j['vram'] / 1024:.1f} GB, since {since(j['asked'])}: {j['why'] or 'its turn is next'}"
        for j in order
    ]
    c, at = store.note("colab")
    text = (
        f"{c['units']:.1f} units left, {c['machines_open']} machines open, {c['units_an_hour_now']:.2f} units an hour (asked {since(at)} ago)"
        if c
        else "not asked yet (gpu-pool colab)"
    )
    out += ["", "Google Colab: " + text]
    for m in store.note("machines")[0] or []:
        out.append(f"        {m['name']} {m['card']}, open for {since(m['opened'])}")
        for j in away:
            if j["machine"] == m["name"]:
                out.append(
                    f"  {j['id']:>5} {j['project'][:16]:16} {j['name'][:26]:26} {j['why']}" + (f", {j['progress']:.0%} done" if j["progress"] else "")
                )
    alarms = [a for a in store.note("alarms")[0] or [] if time.time() - a["at"] < 12 * 3600][-4:]
    if alarms:
        out += ["", "last alarms"] + [f"        {time.strftime('%H:%M', time.localtime(a['at']))} {a['text']}" for a in alarms]
    return "\n".join(line[: shutil.get_terminal_size((160, 40)).columns - 1] if wide else line for line in out)


def as_json(store):
    keys = ("id", "project", "name", "state", "why", "vram", "ram", "vram_now", "ram_now", "progress", "asked", "started", "machine")
    jobs = [{k: j[k] for k in keys} | dict(held=bool(j["frozen"])) for j in store.those("running", "waiting", "for colab", "on colab")]
    return json.dumps(
        dict(live=seen(store), jobs=jobs, colab=store.note("colab")[0], machines=store.note("machines")[0], alarms=store.note("alarms")[0]), indent=1
    )


def colab(store, words):
    s = settings()["colab"]
    if not s["python"]:
        sys.exit("gpu-pool: Colab is not set up; see 'Google Colab' in README.md")
    run = [s["python"], "-X", "utf8", str(HOME / "colab_keeper.py"), "close" if "close" in words else "account"]
    done = subprocess.run(run, capture_output=True, text=True, encoding="utf-8", errors="replace")
    print((done.stdout + done.stderr)[-1500:].strip())
    past = store.note("machines_past")[0] or []
    today = sum(p["units"] for p in past if time.time() - p["at"] < 86400)
    print(f"used in the last 24 hours: about {today:.1f} of at most {s['most_units_a_day']} units")
    for p in past[-6:]:
        when = time.strftime("%m-%d %H:%M", time.localtime(p["at"]))
        print(
            f"  {when} {p['card']:4} {p['minutes']:5.1f} min, about {p['units']:.2f} units; working {p['working']}% of the time, card {p['busy']}% busy, highest memory {p['vram']} of {p['of']} GB"
        )
    return done.returncode


def doctor(store):
    """Is this PC set up so that the pool can protect it?"""
    s, live, bad = settings(), seen(store), 0

    def check(good, text, help=""):
        nonlocal bad
        bad += not good
        print(("  ok    " if good else "  CARE  ") + text + (f"\n          {help}" if help and not good else ""))

    lock = measure.Turn(GUARD)
    alone = lock.take()
    lock.release()
    check(not alone, "the guard is running")
    link = Path(os.environ.get("APPDATA", "")) / r"Microsoft\Windows\Start Menu\Programs\Startup\gpu-pool guard.lnk"
    check(
        link.exists(),
        "the guard starts together with Windows",
        "run install.ps1; without it, jobs are brought back after a crash only when somebody uses gpu-pool",
    )
    check(
        live["locked"] < 1500,
        f"drivers hold {live['locked'] / 1024:.1f} GB of memory locked",
        "a program leaves memory behind; find it with leak_test.py, then restart the PC",
    )
    whole = live["commit"] + live["commit_room"]
    check(
        whole >= 2.5 * live["ram"],
        f"real memory and page file together: {whole / 1024:.0f} GB",
        "a page file of twice the real memory keeps programs alive when memory is short (Windows settings, needs administrator)",
    )
    wsl = Path.home() / ".wslconfig"
    most = (
        next(
            (line.split("=")[1].strip() for line in wsl.read_text("utf8", "replace").splitlines() if line.strip().lower().startswith("memory=")), None
        )
        if wsl.exists()
        else None
    )
    size = float(most[:-2]) if most and most[:-2].isdigit() and most.upper().endswith("GB") else None
    check(
        not size or size * 1024 <= live["ram"] / 2,
        f"Docker and WSL may take {most or 'half of the memory (Windows default)'}",
        f"that is most of this PC's {live['ram'] / 1024:.0f} GB; 4GB to 6GB in {wsl} leaves room for renders",
    )
    tasks = subprocess.run(["schtasks", "/query", "/fo", "csv", "/v"], capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW).stdout.decode(
        "utf8", "replace"
    )
    own = [row for row in csv.reader(io.StringIO(tasks)) if len(row) > 11 and "docker desktop.exe" in row[8].lower() and row[11].lower() == "enabled"]
    help = f"the scheduled task {own[0][1]} starts it; `Disable-ScheduledTask` in an administrator window ends that" if own else ""
    check(not own, "no hidden task starts Docker at the sign-in" if not own else "a hidden task starts Docker at every sign-in", help)
    drive = shutil.disk_usage(STATE).free / 1e9
    check(drive > 10, f"{drive:.0f} GB free on the drive of the pool")
    leaks = {j.get("signature") or j["name"]: j["left_behind"] for j in store.last(200) if j.get("left_behind")}
    check(
        not leaks,
        f"programs of the last 200 jobs that left memory behind: {len(leaks)}",
        "MB left behind each time: " + ", ".join(f"{k} {v}" for k, v in leaks.items()),
    )
    crashes = [r for r in blackbox.reports() if time.time() - time.mktime(time.strptime(r["windows_came_back"], "%Y-%m-%d %H:%M:%S")) < 7 * 86400]
    check(not crashes, f"crashes of the PC in the last 7 days: {len(crashes)}", "`gpu-pool crashes` shows what ran before each")
    check(bool(s["colab"]["python"]), "Google Colab is set up", "optional; see README.md")
    print("everything is well" if not bad else f"{bad} point{'s' if bad > 1 else ''} to look at")
    return 0


def crashes(store):
    found = blackbox.reports()
    if not found:
        print("no crash is known")
    for r in found[-10:]:
        print(f"{r['windows_came_back']}  {r['stop_code']} {r['first_value']}: {r['meaning']}")
        for j in r["jobs"]:
            print(f"    {j['id']:>5} {j['project']} {j['name']}: " + ("ran on this PC" if j["ran_here"] else j["why"] or j["state"]))
        for line in r["last_lines"][-3:]:
            print(f"    {line[:200]}")
        print("    (no black box yet at that time)" if not r["last_lines"] else f"    all lines: {blackbox.CRASHES}")
    return 0


def main(words):
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    if not words or words[0] in ("-h", "--help", "help"):
        print(__doc__)
        return 0
    act, (o, command), store = words[0], options(words[1:]), Store()

    def number():
        if not o["left"] or not o["left"][0].isdigit() or not store.get(int(o["left"][0])):
            sys.exit(f"gpu-pool: which number? {' '.join(o['left'])}")
        return int(o["left"][0])

    if act == "run":
        code = inside_another(store, o, command)
        return code if code is not None else runner.keep(store, new_job(store, o, command))
    if act in ("keep", "adopt"):  # started by submit, or by the guard for a job whose process is gone
        if act == "adopt":
            id, me = number(), measure.programs()[os.getpid()]
            store.set(id, pid=os.getpid(), born=me["started"], about=dict(boot=measure.boot()[0], adopted=True))
        else:
            id = new_job(store, o, command, submitted=True)
        log = open(log_of(id), "ab", buffering=0)
        sys.stdout = sys.stderr = io.TextIOWrapper(log, encoding="utf8", write_through=True)  # one open file for our words and the job's own
        return runner.keep(store, id, log)
    if act == "submit":
        about_job(o, command)
        id = submit(store, words[1:])
        say(f"number {id} is in the queue. Sleep until it has ended: gpu-pool wait {id}")
    elif act == "again":
        id = again(store, number())
        say(f"number {id} is in the queue, the same work as {o['left'][0]}")
    elif act == "wait":
        number()
        return wait(store, [int(x) for x in o["left"]], o.get("for"))
    elif act == "status":
        print(as_json(store) if o["json"] else picture(store))
    elif act == "live":
        os.system("")  # switches on colours and cursor moves in an old window
        try:
            while True:
                page = picture(store)
                print("\x1b[H\x1b[2J" + page, flush=True)
                time.sleep(2)
        except KeyboardInterrupt:
            pass
    elif act == "list":
        for j in store.those("running", "on colab", "waiting", "for colab") + store.last(15):
            used = f"used {(j.get('peak') or 0) / 1024:.1f} GB, memory {(j.get('peak_ram') or 0) / 1024:.1f} of {j['ram'] / 1024:.1f} GB"
            print(
                f"{j['id']:>5} {time.strftime('%m-%d %H:%M', time.localtime(j['asked']))} {j['state']:9} {j['project'][:16]:16} {j['name'][:30]:30} card {j['vram'] / 1024:.1f} GB asked, {used}, code {j['code']}"
            )
    elif act == "log":
        if store.get(number())["state"] == "on colab":
            return subprocess.run([settings()["colab"]["python"], "-X", "utf8", str(HOME / "colab_keeper.py"), "log", str(number())]).returncode
        colab_log = LOGS / f"job_{number()}_colab.log"
        text = "".join(f.read_text("utf8", "replace")[-6000:] for f in (log_of(number()), colab_log) if f.exists())
        print(text or "no log: this job wrote to the window that started it")
    elif act == "cancel":
        store.set(number(), stop=1)
        say(f"number {number()} will stop within a few seconds")
    elif act == "first":
        store.set(number(), about=dict(first=True))
        say(f"number {number()} is next")
    elif act == "colab":
        return colab(store, o["left"])
    elif act == "doctor":
        return doctor(store)
    elif act == "crashes":
        return crashes(store)
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
