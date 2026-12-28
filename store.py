"""The list of jobs, shared by every project and every agent on this PC (state/pool.db), and the settings."""

import contextlib
import hashlib
import json
import os
import re
import sqlite3
import sys
import statistics
import time
from pathlib import Path

HOME = Path(__file__).resolve().parent
PYTHON = str(Path(sys.executable).with_name("python.exe"))  # also when this runs without a window (pythonw)
STATE = Path(os.environ.get("GPU_POOL_STATE") or HOME / "state")  # a test uses its own folder, so it can never touch the real queue
LOGS = STATE / "logs"
LOGS.mkdir(parents=True, exist_ok=True)
# Names of Windows locks. The real queue has the plain names; every other state folder has its own.
TAG = "" if STATE == HOME / "state" else "_" + hashlib.sha256(str(STATE.resolve()).casefold().encode()).hexdigest()[:8]
KEEPER, GUARD = f"Local\\gpu_pool_colab_keeper{TAG}", f"Local\\gpu_pool_guard{TAG}"
WAITING, LIVING, ENDED = ("waiting", "for colab"), ("waiting", "for colab", "running", "on colab"), ("done", "failed", "stopped", "lost")


def cage_name(id):
    return f"Local\\gpu_pool_job{TAG}_{id}"


def merged(base, more):
    return {**base, **{k: merged(base[k], v) if isinstance(v, dict) and isinstance(base.get(k), dict) else v for k, v in more.items()}}


def settings():
    """settings.json, then settings.local.json (this PC only, never published), then what a test wants."""
    s = json.loads((HOME / "settings.json").read_text("utf8"))
    for file in (HOME / "settings.local.json", STATE / "settings.test.json"):
        if file.exists():
            s = merged(s, json.loads(file.read_text("utf8")))
    return s


def signature(command):
    """The same program doing the same kind of work: the program, and the script it was given. 'python|make_faces.py', 'engine'."""
    if not command:
        return ""
    script = next((Path(w).name.lower() for w in command[1:] if re.search(r"\.(py|blend|js|mjs|ps1|sh|bat)$", w, re.I)), "")
    return "|".join(x for x in (Path(command[0]).stem.lower(), script) if x)


class Store:
    def __init__(self, file=None):
        self.file = Path(file or STATE / "pool.db")
        self.db = sqlite3.connect(self.file, timeout=30, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("pragma journal_mode=wal")
        self.db.execute(
            "create table if not exists jobs (id integer primary key autoincrement, name text, project text, state text, pid integer, "
            "born integer, asked real, started real, ended real, code integer, stop integer default 0, machine text, about text)"
        )
        self.db.execute("create table if not exists notes (key text primary key, value text, at real)")

    @staticmethod
    def rescue(file=None):
        """After a crash of the PC the list may be damaged. Then it is put aside (never deleted) and a new one begins."""
        file = Path(file or STATE / "pool.db")
        if not file.exists():
            return None
        try:
            db = sqlite3.connect(file, timeout=30)
            sound = db.execute("pragma quick_check").fetchone()[0] == "ok"
            db.close()
        except sqlite3.DatabaseError:
            sound = False
        if sound:
            return None
        aside = file.with_name(f"{file.stem}.damaged_{time.strftime('%Y%m%d_%H%M%S')}.db")
        for ending in ("", "-wal", "-shm"):
            part = Path(str(file) + ending)
            if part.exists():
                part.replace(str(aside) + ending)
        return aside

    @contextlib.contextmanager
    def turn(self):
        """Only one program at a time may decide, so two can never take the same place."""
        self.db.execute("begin immediate")
        try:
            yield
            self.db.execute("commit")
        except BaseException:
            self.db.execute("rollback")
            raise

    def add(self, name, project, state, pid, born, about):
        words = (name, project, state, pid, born, time.time(), json.dumps(about))
        return self.db.execute("insert into jobs (name, project, state, pid, born, asked, about) values (?,?,?,?,?,?,?)", words).lastrowid

    def set(self, id, about=None, **columns):
        """`about` is merged inside the database in one step: the guard, the keeper and the job's own window write to the same row."""
        parts, values = [f"{k}=?" for k in columns], list(columns.values())
        if about:
            places = ", ".join("?, json(?)" for _ in about)
            parts.append(f"about=json_set(about, {places})")
            values += [x for k, v in about.items() for x in (f"$.{k}", json.dumps(v))]
        if parts:
            self.db.execute(f"update jobs set {', '.join(parts)} where id=?", (*values, id))

    @staticmethod
    def _job(row):
        d = dict(row)
        d["about"] = json.loads(d["about"])
        blank = dict(first=False, light=False, vram=2048, ram=1500, commit=0, cores=2, minutes=None, vram_now=0, ram_now=0, commit_now=0)
        blank.update(shared_now=0, can_resume=False, once=False, why="", order="", frozen=None, progress=None, tries=0, submitted=False)
        blank.update(command=[], colab=None, fetch=None, send=[], cards=[], megabytes=0, longest=None)
        return {**blank, **d["about"], **d}

    def get(self, id):
        row = self.db.execute("select * from jobs where id=?", (id,)).fetchone()
        return row and self._job(row)

    def those(self, *states):
        marks = ",".join("?" * len(states))
        return [self._job(r) for r in self.db.execute(f"select * from jobs where state in ({marks}) order by asked, id", states)]

    def last(self, n=10):
        marks = ",".join(f"'{e}'" for e in ENDED)
        return [self._job(r) for r in self.db.execute(f"select * from jobs where state in ({marks}) order by ended desc limit ?", (n,))]

    def dead(self, living):
        """Jobs whose own window or process is gone (closed, crashed, or the PC was restarted)."""
        gone = lambda j: (p := living.get(j["pid"])) is None or p["started"] != j["born"]
        return [j for j in self.those(*LIVING) if gone(j)]

    def clear_dead(self, living):
        for j in self.dead(living):
            self.set(j["id"], state="lost", ended=time.time(), about=dict(why="its window or process ended without a word"))

    def note(self, key, value=None):
        """Remember `value`, or give back (value, when)."""
        if value is not None:
            words = (key, json.dumps(value), time.time())
            self.db.execute("insert into notes values (?,?,?) on conflict(key) do update set value=excluded.value, at=excluded.at", words)
            return value
        row = self.db.execute("select value, at from notes where key=?", (key,)).fetchone()
        return (json.loads(row[0]), row[1]) if row else (None, 0)

    def alarm(self, kind, text):
        """The last 40 things the owner should know; the same kind is not repeated within ten minutes."""
        old = self.note("alarms")[0] or []
        if any(a["kind"] == kind and time.time() - a["at"] < 600 for a in old):
            return False
        self.note("alarms", (old + [dict(at=time.time(), kind=kind, text=text)])[-40:])
        return True

    def learned(self, sign, project):
        """What earlier runs of the same program really used (MB and minutes), or None."""
        if not sign:
            return None
        rows = [j for j in self.last(400) if j.get("signature") == sign and j["project"] == project and j.get("peak_ram")][:12]
        if not rows:
            return None
        most = lambda key: max((j.get(key) or 0) for j in rows)
        done = [(j["ended"] - j["started"]) / 60 for j in rows if j["state"] == "done" and j["started"]]
        return dict(
            runs=len(rows), vram=most("peak"), ram=most("peak_ram"), commit=most("peak_commit"), minutes=statistics.median(done) if done else None
        )

    def used_by_project(self, now, hours=1):
        """{project: minutes its renders had this PC's card during the last hour}: whoever had it least goes first."""
        since, used = now - hours * 3600, {}
        rows = self.db.execute(
            "select project, started, ended, state from jobs where started is not null and machine is null and coalesce(ended, ?) > ? "
            "and json_extract(about, '$.light') = 0",
            (now, since),
        )
        for project, started, ended, state in rows:
            if state in ("running", *ENDED):
                used[project] = used.get(project, 0) + max(0, min(now, ended or now) - max(since, started)) / 60
        return used

    def speeds(self, s):
        """The settings with the speed of every rented card replaced by what this PC's own jobs measured (from three jobs on)."""
        seen = self.note("speeds")[0] or {}
        better = {n: dict(speed=round(statistics.median(v), 2)) for n, v in seen.items() if len(v) >= 3 and n in s["colab"]["cards"]}
        return merged(s, dict(colab=dict(cards=better))) if better else s
