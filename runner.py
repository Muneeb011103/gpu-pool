"""The whole life of one job: wait for a place, run, be watched, give the place back. Every job has its own small process that does this and
sleeps nearly all the time; only it may touch its job, on its own judgement or because the guard ordered it."""

import collections
import glob
import os
import shutil
import subprocess
import time
from pathlib import Path

import guard
import measure
import pressure
import rules
from colab_worker import progress_in
from store import ENDED, LOGS, cage_name, settings

LOOK = 2.0  # seconds between two looks into the list; costs no AI tokens and next to no processor time
OUT_OF_MEMORY = (
    "out of memory",
    "OUT_OF_DEVICE_MEMORY",
    "bad allocation",
    "MemoryError",
    "std::bad_alloc",
    "Cannot allocate memory",
    "paging file is too small",
)


def say(*words):
    print("gpu-pool:", *words, flush=True)


class OtherLock:
    """The Windows lock of another program on this PC that renders outside this pool. While we hold it they wait, while they hold it we wait."""

    def __init__(self, s):
        self.turn = measure.Turn(s["other_lock"]) if s["other_lock"] else None

    @property
    def mine(self):
        return bool(self.turn and self.turn.mine)

    def others_render(self, running):
        """True when somebody outside this pool holds the lock. When it was free, it is ours afterwards."""
        return bool(self.turn) and not any(j["about"].get("holds_lock") for j in running) and not self.turn.take()

    def take(self, wait_ms=0):
        return bool(self.turn) and self.turn.take(wait_ms)

    def release(self):
        if self.turn:
            self.turn.release()


class Sight:
    """What the guard saw last. When there is no guard and none can be started, this job looks for itself."""

    def __init__(self, store):
        self.store, self.since, self.eyes, self.busy = store, None, None, collections.deque(maxlen=60)

    def now(self):
        live, at = self.store.note("live")
        if live and time.time() - at < guard.FRESH:
            self.since = None
            return live
        guard.ensure()
        self.since = self.since or time.time()
        if time.time() - self.since < 25:
            return None
        self.eyes = self.eyes or guard.Eyes()
        try:
            live, _ = self.eyes.look()
        except (RuntimeError, OSError) as trouble:
            say(trouble)
            return None
        self.store.clear_dead(measure.programs())
        self.busy.append((live["at"], live["busy"]))
        live["busy_minute"] = sum(b for _, b in self.busy) / len(self.busy) if live["at"] - self.busy[0][0] >= 40 else None
        return live


def disk_free(folder):
    try:
        return shutil.disk_usage(folder).free // measure.MB
    except OSError:
        return 1e9


def keep(store, id, log=None):
    """Until the job has ended for good. The answer is its exit code."""
    while True:
        code, lock = wait_for_place(store, id)
        if code is not None:
            return code
        code = run_here(store, id, log, lock)
        if code is not None:
            return code


def wait_for_place(store, id):
    """Sleeps until the job may start here: (None, the other program's lock, which stays with the job). Or (its code, None) when it ended
    without running here."""
    s, sight, told = settings(), Sight(store), ""
    lock = OtherLock(s)
    while True:
        job = store.get(id)
        if job["stop"]:
            lock.release()
            store.set(id, state="stopped", code=130, ended=time.time())
            say(f"number {id} was cancelled")
            return 130, None
        if job["state"] in ("for colab", "on colab"):
            lock.release()
            code = follow_colab(store, id, sight, lock)
            if code is not None:
                return code, None
            job, told = store.get(id), ""  # Google had no card, or the card here is free: back in the line for this PC
        live = sight.now()
        if live is None:
            time.sleep(1)
            continue
        live["disk_free"], card = disk_free(job["cwd"]), rules.needs_card(job)
        with store.turn():
            running, waiting, now = store.those("running"), store.those("waiting"), time.time()
            outside = card and lock.others_render(running)
            why = rules.why_not_now(job, waiting, running, live, s, now, outside, store.used_by_project(now))
            if not why:
                holds = card and not job["light"] and lock.mine
                store.set(id, state="running", started=now, ended=None, code=None, about=dict(holds_lock=holds, why="", order="", frozen=None))
            elif why != job["why"]:
                store.set(id, about=dict(why=why))
        if why or not holds:
            lock.release()
        if not why:
            return None, lock
        kind = why.split(";")[0].split(" is ")[0][:18]
        if kind != told:
            say(f"number {id} waits: {why}")
            told = kind
        if job["colab"]:
            c = store.speeds(s)
            units = store.note("colab")[0] or {}
            cards = units.get("cards") or list(s["colab"]["cards"])
            if rules.local_or_colab(job, why, running, cards, units.get("units", 0), live, c, now, job["megabytes"]) == "colab":
                store.set(id, state="for colab")
                say(f"number {id} goes to Google Colab; that ends sooner")
                continue
        first = next((j["id"] for j in rules.in_order(waiting) if not j["light"] and rules.needs_card(j)), None)
        if outside and id == first:
            lock.take(int(LOOK * 1000))  # stand in the lock's own line; only looking now and then would never find it free
        else:
            time.sleep(LOOK)


def progress_of(job, log):
    """How much is done, 0 to 1, or None: the files it has finished (--done-files with --of), else what it says itself in its log."""
    if job.get("done_files") and job.get("of"):
        return min(1.0, len(glob.glob(str(Path(job["cwd"]) / job["done_files"]))) / job["of"])
    if log is None:
        return None
    try:
        with open(LOGS / f"job_{job['id']}.log", "rb") as f:
            f.seek(max(0, os.path.getsize(f.name) - 3000))
            return progress_in(f.read().decode("utf8", "replace"))
    except OSError:
        return None


def said_out_of_memory(job, log):
    if log is None:
        return False
    try:
        with open(LOGS / f"job_{job['id']}.log", "rb") as f:
            f.seek(max(0, os.path.getsize(f.name) - 6000))
            text = f.read().decode("utf8", "replace").lower()
        return any(w.lower() in text for w in OUT_OF_MEMORY)
    except OSError:
        return False


def run_here(store, id, log, lock):
    """Runs the job on this PC. Its exit code, or None when it was sent back into the queue."""
    s, job = settings(), store.get(id)
    beside = len(store.those("running")) > 1
    say(f"number {id} started after {time.time() - job['asked']:.0f} s" + (f", try {job['tries'] + 1}" if job["tries"] else ""))
    cage, locked, began, held_for = measure.Cage(cage_name(id)), measure.driver_locked(), measure.awake_clock(), 0.0
    held_since, slow, code, back = None, 0, 1, None
    environment = {**s["job_env"], **os.environ, **((job.get("env") or {}) if job.get("adopted") else {})}
    environment.update(GPU_POOL_JOB=str(id), GPU_POOL_TRY=str(job["tries"] + 1))
    more = dict(cwd=job["cwd"], env=environment)
    if log:
        more.update(stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
    try:
        command = [shutil.which(job["command"][0]) or job["command"][0], *job["command"][1:]]
        process = cage.start(command, lower=True, **more)
        while process.poll() is None:
            try:
                process.wait(1.0)
                continue
            except subprocess.TimeoutExpired:
                pass
            job, clock = store.get(id), measure.awake_clock()
            if job["stop"]:
                say(f"number {id} was cancelled")
                code = 130
                break
            live, at = store.note("live")
            guarded = time.time() - at < 40
            if not guarded:
                guard.ensure()
            if job["order"] == "hold" and not cage.held and guarded:
                cage.hold_still()
                held_since, times = clock, (job.get("held_times") or 0) + 1
                about = dict(at=time.time(), ram=job["ram_now"], times=times, card="card is full" in job.get("order_why", ""))
                store.set(id, about=dict(order="", frozen=about, held_times=times))
                say(f"number {id} is held still: {job.get('order_why')}. Nothing is lost, it goes on by itself")
            elif cage.held and (job["order"] == "go on" or not guarded):  # without a guard nobody would ever wake it
                cage.go_on()
                held_for, held_since = held_for + clock - held_since, None
                store.set(id, about=dict(order="", frozen=None))
                say(f"number {id} goes on: {job.get('order_why') if guarded else 'the guard is gone'}")
            elif job["order"] == "back":
                back = job.get("order_why") or "memory was needed"
                break
            worked = clock - began - held_for - (clock - held_since if held_since else 0)
            if job["longest"] and worked > job["longest"] * 60:
                say(f"number {id} took longer than {job['longest']:g} minutes and was stopped")
                code = 124
                break
            if clock - slow < 4:
                continue
            slow = clock
            if live and guarded and job["commit_now"]:  # it may grow into what is really there, but never take the last of it
                room = live["commit_free"] + live.get("commit_room", 0) - s["commit_dry"]
                cage.limit(max(round(job["commit_now"] + max(512, room)), 1024))
            done = progress_of(job, log)
            if done is not None and done != job["progress"]:
                store.set(id, about=dict(progress=round(done, 3)))
            if not job["light"] and rules.needs_card(job) and lock.turn and not lock.mine and lock.take():
                store.set(id, about=dict(holds_lock=True))  # the job that held it before us has ended
        else:
            code = process.returncode
    except (OSError, ValueError) as trouble:
        say(f"number {id} could not start: {trouble}")
        code = 127
    finally:
        cage.end()
        job, peak_commit = store.get(id), max(store.get(id).get("peak_commit") or 0, cage.peak_commit())
        near_fence = bool(cage.fence) and peak_commit > cage.fence - 300
        cage.close()
        lock.release()
        blank = dict(vram_now=0, shared_now=0, ram_now=0, commit_now=0, holds_lock=False, frozen=None, order="", peak_commit=round(peak_commit))
        if back is None and code not in (0, 124, 130) and (near_fence or said_out_of_memory(job, log)) and not job["once"]:
            if job.get("own_shortages", 0) < s["tries"]["out_of_memory"]:
                back = "it ran out of memory itself"
        state = "stopped" if code == 130 else "done" if code == 0 else "failed"
        if back:
            state, code = send_back(store, job, back, blank, s)
        store.set(id, state=state, code=code, ended=None if state in ("waiting", "for colab") else time.time(), about=blank)
        if not beside and state != "waiting":
            look_for_leak(store, job, locked)
    job = store.get(id)
    if state in ("waiting", "for colab"):
        return None
    peak = job.get("peak") or 0
    if peak and job["vram"] > 1.6 * peak + 300:
        less = max(0.5, round(peak * 1.2 / 512) / 2)
        say(f"it used {peak / 1024:.1f} GB at most, {job['vram'] / 1024:.1f} GB was asked; next time --vram {less:g} lets more work through")
    return code


def send_back(store, job, why, blank, s):
    """A job gives up its place because of memory. It keeps its position in the line and asks for what it was really seen to use."""
    times, own = job["tries"] + 1, why.startswith("it ran out")
    if job["once"] or times > s["tries"]["sent_back"]:
        blank["why"] = f"stopped: {why}" + ("; it may be started only once" if job["once"] else f"; that was try {times}")
        say(f"number {job['id']} {blank['why']}")
        return "failed", 75
    live = store.note("live")[0] or {}
    need = pressure.new_need(job, live.get("total", 0), why)
    if own:  # it saw less than it wanted, so what it used is not what it needs
        need = dict(vram=round(need["vram"] * 1.3), ram=round(need["ram"] * 1.3), commit=round(need["commit"] * 1.3))
        blank["own_shortages"] = job.get("own_shortages", 0) + 1
    here = not live or rules.can_ever_run_here({**job, **need}, live, s)
    if not here and not job["colab"]:
        need = dict(
            vram=min(need["vram"], max(job["vram"], live["total"] - s["vram_reserve"])),
            ram=min(need["ram"], max(job["ram"], live["ram"] - s["windows_needs"])),
            commit=need["commit"],
        )
    done = f"{job['progress']:.0%} was done; " if job["progress"] else ""
    goes = "it goes on where it stopped" if job["can_resume"] else "it begins again"
    blank.update(tries=times, why=f"sent back: {why}", **need)
    say(
        f"number {job['id']} is back in the queue: {why}. {done}{goes}, and asks for {need['vram'] / 1024:.1f} GB on the card and {need['ram'] / 1024:.1f} GB of memory"
    )
    return "waiting" if here or not job["colab"] else "for colab", None


def look_for_leak(store, job, locked):
    """Memory that stays locked in a driver after a program has ended is gone until the next restart. Many small losses crash a PC."""
    time.sleep(2)
    lost = measure.driver_locked() - locked
    if lost > 60 and not store.those("running"):
        store.set(job["id"], about=dict(left_behind=round(lost)))
        s = settings()
        runs = max(1, int((s["locked_limit"] - measure.driver_locked()) / lost))
        text = f"{lost:.0f} MB of the PC's memory stayed locked in a driver after number {job['id']} ({job.get('signature')}) ended"
        say(f"WARNING: {text}. About {runs} more such runs are possible before the PC must be restarted; test the program with leak_test.py")
        store.alarm("leak", text)


def follow_colab(store, id, sight, lock):
    """The job runs on a rented machine; one keeper process looks after all machines. Here we only sleep until it has ended."""
    s, told, looked = settings(), "", time.time()
    while True:
        job = store.get(id)
        if (
            job["state"] == "for colab" and job["command"] and time.time() - looked > 12
        ):  # still collected for a machine: is the card here free again?
            looked, live = time.time(), sight.now()
            if live:
                live["disk_free"] = disk_free(job["cwd"])
                with store.turn():
                    running, now = store.those("running"), time.time()
                    outside = rules.needs_card(job) and lock.others_render(running)
                    lock.release()
                    why = rules.why_not_now(job, store.those("waiting"), running, live, s, now, outside, store.used_by_project(now))
                    if store.get(id)["state"] == "for colab" and not why and rules.can_ever_run_here(job, live, s):
                        store.set(id, state="waiting", about=dict(why="the card of this PC is free again"))
                job = store.get(id)
        if job["state"] == "waiting":
            say(f"number {id}: {job['why']}")
            return None
        if job["state"] in ENDED:
            say(f"number {id} {job['state']} on Colab" + (f": {job['why']}" if job["why"] else ""))
            return job["code"] if job["code"] is not None else 1
        if job["stop"] and job["state"] == "for colab":
            return None
        if not s["colab"]["python"]:
            store.set(id, state="failed", code=1, ended=time.time(), about=dict(why="Colab is not set up: settings.local.json needs colab.python"))
            continue
        guard.ensure_keeper(s)
        text = job["why"] + (f" ({job['progress']:.0%} done)" if job["progress"] else "")
        kind = f"{job['why'].split(':')[0]} {int((job['progress'] or 0) * 4)}"  # the numbers behind the colon change every minute
        if job["why"] and kind != told:
            told = kind
            say(f"number {id}: {text}")
        time.sleep(LOOK * 2)
