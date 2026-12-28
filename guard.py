"""One quiet program that looks after the PC while nobody is there. It starts with Windows and with the first job, and there is only one.

It measures the card and the memory for everybody (so twenty waiting jobs do not wake the card twenty times), keeps the black box, holds jobs
still or sends them back when memory runs out, brings jobs back after a crash or restart, and makes sure that somebody looks after rented
machines. It uses no AI tokens. It only ever touches jobs of this pool, never other programs."""

import collections
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import blackbox
import measure
import pressure
import rules
from store import GUARD, HOME, KEEPER, LOGS, PYTHON, STATE, TAG, Store, cage_name, settings

FRESH = 12  # seconds a look stays true for the others


def start_alone(command, log):
    """A program that goes on when the window or the agent that started it is closed."""
    flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    with open(log, "ab") as out:
        more = dict(stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, close_fds=True)
        try:
            return subprocess.Popen(command, creationflags=flags | 0x01000000, **more)  # also out of the caller's own cage
        except OSError:
            return subprocess.Popen(command, creationflags=flags, **more)


def ensure():
    """Starts the guard when there is none. Inside a job of the pool nothing is started: it would live in that job's cage and die with it."""
    if os.environ.get("GPU_POOL_JOB"):
        return
    lock = measure.Turn(GUARD)
    if lock.take():
        lock.release()
        start_alone([PYTHON, "-X", "utf8", str(HOME / "guard.py")], LOGS / "guard.log")


def ensure_keeper(s):
    """Starts the program that looks after rented machines when there is none."""
    lock = measure.Turn(KEEPER)
    if not s["colab"]["python"] or not lock.take():
        return False
    lock.release()
    start_alone([s["colab"]["python"], "-X", "utf8", str(HOME / "colab_keeper.py"), "keep"], LOGS / "colab_keeper.log")
    return True


class Eyes:
    """One look at the whole PC."""

    def __init__(self):
        self.card, self.users, self.pages, self.room, self.trouble = measure.Card(), measure.CardUsers(), None, (0, 0), ""
        self.known = None

    def look(self, card_in_use=True):
        """The numbers rules.py and pressure.py decide with, and {pid: (MB on the card, MB beside it)}."""
        now, k, users = time.time(), measure.kernel(), self.users.read()
        if now - self.room[1] > 60:
            self.room = (measure.page_file_room(), now)
        slow = 0
        if self.pages and now > self.pages[1]:
            slow = max(0, k["pages_in"] - self.pages[0]) / (now - self.pages[1])
        self.pages = (k["pages_in"], now)
        live = dict(at=now, cores=os.cpu_count(), commit_room=self.room[0], locked=k["locked"], nonpaged_pool=k["nonpaged_pool"], **measure.ram())
        live["pages_in"] = slow
        if card_in_use or any(card > 60 for card, _ in users.values()):
            try:
                self.known, self.trouble = self.card.read(), ""
            except (RuntimeError, OSError) as trouble:
                self.trouble = str(trouble)
        elif self.card.node is not None:  # nobody uses it: Windows alone is asked, the driver is left in peace
            total = self.card.size()
            self.known = dict(total=total, used=0, free=total, busy=0, hot=self.card.last["hot"], asleep=self.card.asleep())
        else:
            self.known = self.known or self.card.read()
        if self.known is None:
            raise RuntimeError(self.trouble or "the graphics card cannot be read")
        return {**live, **self.known}, users


class Guard:
    def __init__(self, store):
        self.store, self.eyes, self.box, self.memory = store, Eyes(), blackbox.BlackBox(), {}
        self.busy, self.heavy, self.work, self.said = collections.deque(maxlen=90), None, {}, ""
        self.boot, self.booted = measure.boot()
        self.began, self.cared, self.made_room, self.short_since = time.time(), 0, 0, None
        starts = [at for at, _, _ in blackbox.unclean_starts(2)]
        self.crashed_at = starts[-1] if starts and not TAG else None
        self.settling = 0

    def look(self):
        s, running = settings(), self.store.those("running")
        live, users = self.eyes.look(any(j["vram"] > 0 for j in running))
        everything, now = measure.programs(), live["at"]
        used = {}
        for j in running:
            cage = measure.Cage(cage_name(j["id"]), watch=True)
            pids = [p for p in cage.pids() if p in everything]
            cage.close()
            if pids:
                total = lambda key: round(sum(everything[p][key] for p in pids))
                card, beside = (round(sum(users.get(p, (0, 0))[n] for p in pids)) for n in (0, 1))
                used[j["id"]] = dict(vram_now=card, shared_now=beside, ram_now=total("whole"), commit_now=total("asked"))
        pretend = STATE / "pretend.json"
        if TAG and pretend.exists():  # only in a test's own state folder: a PC that is short of memory, without making this one short
            told = json.loads(pretend.read_text("utf8"))
            live.update(told.get("live", {}))
            for id, numbers in told.get("jobs", {}).items():
                if int(id) in used:
                    used[int(id)].update(numbers)
        signed_in = min((filetime(p["started"]) for p in everything.values() if p["name"].lower() == "explorer.exe"), default=self.booted)
        self.settling, live["wake_free"] = rules.after_a_crash(now, signed_in, self.crashed_at, s)
        live.setdefault("settling", self.settling)
        heavy = {j["id"] for j in running if not j["light"] and j["vram"] > 0}
        if heavy != self.heavy:
            self.busy.clear()  # how busy the card is must be measured anew
            self.heavy = heavy
        self.busy.append((now, live["busy"]))
        minute = [b for t, b in self.busy if now - t <= 60]
        live["busy_minute"] = sum(minute) / len(minute) if minute and now - self.busy[0][0] >= 40 else None
        with self.store.turn():
            for j in running:
                if j["id"] in used:
                    n = used[j["id"]]
                    j.update(n)
                    tops = dict(peak=n["vram_now"], peak_ram=n["ram_now"], peak_commit=n["commit_now"])
                    self.store.set(j["id"], about={**n, **{k: max(v, j.get(k) or 0) for k, v in tops.items()}})
            live["level"] = pressure.level(live, s)
            self.store.note("live", {k: round(v, 1) if isinstance(v, float) else v for k, v in live.items()})
        return s, live, running, users, everything

    def biggest(self, everything, count=3):
        by = collections.Counter()
        for p in everything.values():
            by[p["name"]] += p["whole"]
        return " ".join(f"{n}:{mb:.0f}MB" for n, mb in by.most_common(count))

    def act(self, s, live, running, everything):
        order = pressure.next_order(running, live, s, live["at"], self.memory)
        if order:
            id, what, why = order
            self.memory["last"] = live["at"]
            self.store.set(id, about=dict(order=what, order_why=why))
            self.say(f"number {id}: {what}: {why}")
            self.store.alarm(what, f"number {id}: {what}: {why}")
        elif live["level"] >= pressure.SHORT and self.memory.get("short", 0) >= 3 and not any(j["ram_now"] >= s["worth_holding"] for j in running):
            text = f"only {live['ram_free'] / 1024:.1f} GB of memory is free and no job of the pool is the reason. Biggest: {self.biggest(everything, 4)}"
            if self.store.alarm("others", text):
                self.say(text)
        if live["locked"] >= s["locked_limit"]:
            text = f"drivers hold {live['locked'] / 1024:.1f} GB locked: restart the PC (Restart, not Shut down) before the next renders"
            if self.store.alarm("locked", text):
                self.say(text)

    def care(self, s, everything):
        """Jobs whose own window is gone, rented machines nobody looks after, and memory for a job that waits only for that."""
        now = time.time()
        if now - self.booted < 90 and not TAG:
            return  # let Windows start first
        for j in self.store.dead(everything):
            if self.settling and j["state"] in ("running", "waiting"):
                continue  # its turn comes when the PC has settled; what runs on a paid machine is looked for at once
            restarted = j.get("boot") not in (None, self.boot)
            verdict, why = after_death(j, restarted, s)
            self.say(f"number {j['id']} ({j['name']}): {verdict}: {why}")
            if verdict != "again":
                self.store.set(j["id"], state=verdict, ended=now, code=None if verdict == "lost" else 1, about=dict(why=why, frozen=None, order=""))
                continue
            crashes, me = j.get("crashes", 0) + (restarted and j["state"] == "running"), everything[os.getpid()]
            state = "waiting" if j["state"] == "running" else j["state"]
            self.store.set(
                j["id"],
                state=state,
                pid=os.getpid(),
                born=me["started"],
                about=dict(crashes=crashes, revived=not restarted, adopted=True, boot=self.boot, why=why, frozen=None, order=""),
            )
            start_alone([PYTHON, "-X", "utf8", str(HOME / "gpu_pool.py"), "adopt", str(j["id"])], LOGS / f"job_{j['id']}.log")
        if self.store.those("for colab", "on colab") or self.store.note("machines")[0]:
            tick, at = self.store.note("keeper")
            if ensure_keeper(s):
                self.say("nobody looked after the rented machines; the keeper was started")
            elif tick and now - at > 400 and (p := everything.get(tick["pid"])) and p["started"] == tick["born"]:
                self.say("the keeper of the rented machines hangs; it is started again and takes them over")
                subprocess.run(["taskkill", "/F", "/PID", str(tick["pid"])], capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)

    def make_room(self, s, live, everything):
        """A job waits only because real memory is missing, or the PC itself is short of it. Programs that did nothing for a while (browsers in
        the background, chat programs) are asked to give back what they do not use now. They keep running and nothing is closed."""
        patience = rules.room_wanted(live, self.store.those("waiting"), s)
        if patience is None:
            self.short_since, self.work = None, {}
            return
        if self.short_since is None:
            self.short_since, self.work = live["at"], {p: v["work"] for p, v in everything.items()}
        if live["at"] - self.short_since < patience or live["at"] - self.made_room < 180:
            return
        front, ours = measure.front_program(), {os.getpid()} | {j["pid"] for j in self.store.those("waiting", "running", "for colab", "on colab")}
        for j in self.store.those("running"):
            cage = measure.Cage(cage_name(j["id"]), watch=True)
            ours |= set(cage.pids())
            cage.close()
        idle = [
            p
            for p, v in everything.items()
            if v["whole"] >= 40 and p not in ours and p != front and v["work"] - self.work.get(p, 0) < 2_000_000 and p in self.work
        ]
        asked, before = sum(measure.give_back_unused(p) for p in idle), live["ram_free"]
        time.sleep(3)
        gained, self.made_room, self.short_since = measure.ram()["ram_free"] - before, live["at"], None
        self.say(f"asked {asked} idle programs for memory they do not use: {gained:+.0f} MB free")

    def say(self, text):
        print(time.strftime("%m-%d %H:%M:%S"), text, flush=True)

    def after_start(self):
        """Once, when the guard starts: was the last end of Windows a crash?"""
        for r in blackbox.report_new_crashes(self.store):
            here = ", ".join(f"{j['id']} {j['name']}" for j in r["jobs"] if j["ran_here"]) or "none"
            text = f"the PC crashed before {r['windows_came_back']} ({r['stop_code']}, {r['first_value']}): {r['meaning']}. Jobs on the card: {here}"
            self.say(text)
            if time.time() - time.mktime(time.strptime(r["windows_came_back"], "%Y-%m-%d %H:%M:%S")) < 86400:
                self.store.alarm("crash " + r["windows_came_back"], text)


def after_death(job, restarted, s):
    """What happens to a job whose own window or process is gone: ("again" | "lost" | "failed" | "stopped", why)."""
    if job["stop"]:
        return "stopped", "cancelled"
    if restarted:
        if job["state"] == "on colab":
            return "again", "the PC was restarted; its rented machine is looked for"  # paid work: also for a job whose window is gone
        if not job["submitted"]:
            return "lost", "the PC was restarted and the window that asked is gone; `gpu-pool again` repeats it"
        if job["state"] == "running" and job.get("crashes", 0) >= s["tries"]["pc_crash"]:
            return "failed", f"the PC went down {job['crashes'] + 1} times while it ran, so it is not started again by itself"
        return "again", "the PC was restarted; " + (
            "it goes on where it stopped" if job["can_resume"] and job["state"] == "running" else "it is in the queue again"
        )
    if job["submitted"] and not job.get("revived"):
        return "again", "its process ended without a word"
    return "lost", "its window or process ended without a word"


def filetime(t):
    """Windows' time of a program's start as seconds since 1970."""
    return t / 1e7 - 11644473600


def fingerprint():
    return max(f.stat().st_mtime for f in HOME.glob("*.py"))


def fault_in_new_code():
    """Tries the changed code in a program of its own, with a private list of jobs. "" when it works, else its last words."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as private:
        run = dict(
            env={**os.environ, "GPU_POOL_STATE": private}, capture_output=True, text=True, timeout=60, creationflags=subprocess.CREATE_NO_WINDOW
        )
        try:
            done = subprocess.run([PYTHON, "-X", "utf8", str(HOME / "guard.py"), "check"], **run)
        except (OSError, subprocess.TimeoutExpired) as trouble:
            return type(trouble).__name__
    return "" if done.returncode == 0 else (done.stderr.strip().splitlines() or ["it ended without a word"])[-1][:300]


def check():
    """One whole round without any job. An error in here means that this version must not take over."""
    import gpu_pool
    import runner

    guard = Guard(Store())
    s, live, running, users, everything = guard.look()
    guard.act(s, live, running, everything)
    guard.care(s, everything)
    guard.make_room({**s, "make_room": False}, live, everything)
    rules.fits(dict(id=0, light=False, vram=1, ram=1, commit=0, cores=1), running, live, s)
    gpu_pool.picture(guard.store)
    runner.Sight(guard.store)
    return 0


def main():
    for stream in (sys.stdout, sys.stderr):
        if stream:
            stream.reconfigure(encoding="utf-8", errors="replace")
    lock = measure.Turn(GUARD)
    if not lock.take():
        return 0
    damaged = Store.rescue()
    guard, wrong, code_then = Guard(Store()), 0, fingerprint()
    guard.say(f"the guard starts (program {os.getpid()})" + (f"; the list of jobs was damaged and is kept as {damaged.name}" if damaged else ""))
    checked = 0
    while True:
        changed = fingerprint()
        if changed != code_then and time.time() - changed > 10:  # looked at first, so also a guard whose every look fails gets the repair
            fault = fault_in_new_code()
            if not fault:
                guard.say("the code has changed; the guard starts again")
                lock.release()
                start_alone([PYTHON, "-X", "utf8", str(HOME / "guard.py")], LOGS / "guard.log")
                return 0
            guard.say(f"the new code does not work, so the old one goes on: {fault}")
            code_then = changed
        try:
            s, live, running, users, everything = guard.look()
            guard.act(s, live, running, everything)
            guard.box.write(live, live["level"], running, guard.biggest(everything))
            if live["at"] - guard.cared > 6:
                guard.cared = live["at"]
                guard.care(s, everything)
                guard.make_room(s, live, everything)
                measure.stay_awake(bool(running or guard.store.those("on colab")))
            if live["at"] - checked > (60 if live["at"] - guard.began < 300 else 86400) and not TAG:
                checked = live["at"]  # Windows writes its own report a little after the start
                guard.after_start()
            quiet = not running and not live["level"] and not guard.store.those("waiting", "for colab", "on colab")
            wrong = 0
            time.sleep(5 if quiet else 1.5)
        except Exception as trouble:  # the guard must outlive every single fault; jobs measure for themselves when it is gone
            wrong += 1
            guard.say(f"trouble {wrong}: {type(trouble).__name__}: {str(trouble)[:300]}")
            if wrong >= 20:
                guard.say("the guard gives up and is started again by the next job")
                return 1
            time.sleep(min(30, 2 * wrong))


if __name__ == "__main__":
    sys.exit({"start": ensure, "check": check}.get("".join(sys.argv[1:]), main)())
