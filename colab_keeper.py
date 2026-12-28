"""Rents Google Colab machines for the jobs that wait for one, fills them, and gives every machine back. It runs in the environment of
Google's own Colab tool and ends by itself.

  colab_keeper.py keep      look after machines until no job is left (started by gpu-pool)
  colab_keeper.py account   units left, machines open
  colab_keeper.py close     end every machine of the account, also those of other projects

What keeps a machine from being billed for nothing: it is closed when no job is left for it; it is closed in `finally` when anything here
fails; the machine ends itself when this PC is silent too long (crash, no internet, closed lid); the guard starts this keeper again when it
died or hangs; and a keeper that starts takes over machines that still work and closes all others. No more than a day's share of units is
ever used."""

import base64
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent))
import measure
import requests
import rules
from colab_cli.common import state as colab_state
from store import HOME, KEEPER, LOGS, Store, settings

PIECE, guard = 3 * 2**20, threading.RLock()
START = """
import subprocess, os, time
if not os.path.exists('/content/pool/started'):
    open('/content/pool/started', 'w').write('1')
    subprocess.Popen(['python3', '/content/pool/worker.py'], stdout=open('/content/pool/worker.log', 'w'), stderr=subprocess.STDOUT, start_new_session=True); time.sleep(3)
while subprocess.run(['pgrep', '-f', '/content/pool/worker.py'], capture_output=True).returncode == 0: time.sleep(5)
time.sleep(20)
from google.colab import runtime
for _ in range(20):
    try: runtime.unassign(); break
    except Exception: time.sleep(15)
"""


class Trouble(RuntimeError):
    pass


class Unwanted(Exception):
    """The job was cancelled."""


class NoCard(Trouble):
    """Google has none to give now; not a fault of the job."""


def say(*words):
    print(time.strftime("%m-%d %H:%M:%S"), *words, flush=True)


def account(store):
    from colab_cli.client import TUN_ENDPOINT
    from pydantic import BaseModel

    class Answer(BaseModel):
        currentBalance: float = 0.0
        consumptionRateHourly: float = 0.0
        assignmentsCount: float = 0.0
        eligibleGpus: list[str] = []

    with guard:
        a = colab_state.client._issue_request(f"{colab_state.client.colab_domain.rstrip('/')}{TUN_ENDPOINT}/ccu-info", schema=Answer)
    about = dict(units=a.currentBalance, units_an_hour_now=a.consumptionRateHourly, machines_open=int(a.assignmentsCount), cards=a.eligibleGpus)
    return store.note("colab", about)


def open_machines():
    """[(address, name)] of every machine Google has open for this account. The names are read from the file each time: the client keeps the
    list it read first, and a machine rented later would never be found by its name."""
    with guard:
        names = {s.endpoint: name for name, s in colab_state.store.list().items()}
        return [(a.endpoint, names.get(a.endpoint, "")) for a in colab_state.client.list_assignments()]


def close_machines(only=None):
    """Ends rented machines: all, or those whose name starts with `only`. Asks Google what is open, so a machine we forgot is found too."""
    closed = []
    for _ in range(4):
        mine = [m for m in open_machines() if only is None or m[1].startswith(only)]
        if not mine:
            return sorted(set(closed))
        for address, name in mine:
            try:
                with guard:
                    colab_state.client.unassign(address)
                closed.append(name or address)
            except Exception as trouble:
                say("closing failed, trying again:", type(trouble).__name__)
        time.sleep(4)
    raise Trouble("a machine could not be closed; open https://colab.research.google.com and end it by hand under Runtime > Manage sessions")


def spent_today(store, machines, c, now):
    past = sum(p["units"] for p in store.note("machines_past")[0] or [] if now - p["at"] < 86400)
    return past + sum((now - m.opened) / 3600 * c["cards"][m.card]["units"] for m in machines if not m.opening)


class Machine(threading.Thread):
    """One rented machine. The main loop gives it jobs through the list of jobs; it sends them, watches them and brings the results home."""

    beat = time.time()  # when the main loop was last alive; without it nobody would close the machine

    def __init__(self, cards, reason, known=None, second=False):
        super().__init__(daemon=True)
        self.cards, self.card, self.opened, self.second, self.taken_over = cards, cards[0], time.time(), second, bool(known)
        self.name = known["name"] if known else f"pool-{uuid.uuid4().hex[:8]}"
        self.closing, self.opening, self.draining, self.giving_up = False, not known, False, False
        self.busy, self.free_since, self.trouble, self.cell, self.heard, self.refused = None, None, "", None, 0, 0
        self.seen = dict(looks=0, working=0, busy=[], vram=0)
        if known:
            self.card, self.opened = known["card"], known["opened"]
        say(f"{self.name} {self.card}: taken over again" if known else f"asking for a machine: {' or '.join(cards)} for {reason}")

    def facts(self):
        return {k: getattr(self, k) for k in ("name", "card", "opened", "closing", "busy", "opening", "draining")}

    def tool(self, *words, seconds):
        more = dict(capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=seconds, creationflags=subprocess.CREATE_NO_WINDOW)
        environment = {**os.environ, "PYTHONIOENCODING": "utf-8", "COLAB_CLI_ASSIGN_RETRIES": "0"}
        try:
            r = subprocess.run([str(Path(sys.executable).with_name("colab.exe")), *words], env=environment, **more)
            return r.stdout + r.stderr
        except subprocess.TimeoutExpired:
            return "no answer"

    def ask(self, method, remote, tries=5, **more):
        for n in range(tries):
            try:
                with guard:
                    session = colab_state.get_session(self.name, ignore_missing_session=True)
                if session is None:
                    raise Trouble("the machine is gone")
                place = f"{session.url.rstrip('/')}/api/contents/{quote(f'content/pool/{remote}'.strip('/'))}"
                words = dict(params={"authuser": "0", **more.get("params", {})}, headers={"X-Colab-Runtime-Proxy-Token": session.token})
                a = requests.request(method, place, json=more.get("json"), timeout=(20, 90), **words)
            except Trouble:
                raise
            except Exception as trouble:
                why = type(trouble).__name__  # its text would hold the address of the machine
            else:
                if a.status_code < 300:
                    return a.json() if a.content else {}
                why = f"HTTP {a.status_code}"
                if a.status_code == 404:
                    break
            time.sleep(2 * (n + 1))
        raise Trouble(f"{method} {remote}: {why}")

    def folder(self, remote):
        self.ask("PUT", remote, json={"type": "directory"})

    def put(self, data, remote, unwanted=lambda: False):
        source = open(data, "rb") if isinstance(data, Path) else io.BytesIO(data)
        size, sent, n = data.stat().st_size if isinstance(data, Path) else len(data), 0, 0
        about = dict(name=remote.rsplit("/", 1)[-1], path=f"content/pool/{remote}", type="file", format="base64")
        with source:
            while True:
                if unwanted():
                    raise Unwanted  # cancelled while its files were still travelling
                piece = source.read(PIECE)
                n, sent = n + 1, sent + len(piece)
                last = sent >= size
                self.ask("PUT", remote, json=dict(about, chunk=-1 if last and n > 1 else n, content=base64.b64encode(piece).decode()))
                if last:
                    return
                self.here()

    def get(self, remote, tries=5):
        answer = self.ask("GET", remote, tries, params=dict(content="1", type="file", format="base64"))
        return base64.b64decode(answer.get("content") or "")

    def here(self):
        if time.time() - self.heard > 40:
            self.heard = time.time()
            self.put(b"here", "alive")

    def open(self):
        store = Store()
        for card in self.cards:
            said = self.tool("new", "-s", self.name, "--gpu", card, seconds=120)
            if "READY" in said:
                self.card, self.opened = card, time.time()
                store.note("no_card", dict(times=0, until=0))
                break
            store.note("refused_cards", {**(store.note("refused_cards")[0] or {}), card: time.time()})
        else:
            raise NoCard(f"no card was free ({', '.join(self.cards)}): {(said.strip().splitlines() or ['no answer'])[-1][:200]}")
        s = settings()
        for f in ("", "jobs"):
            self.folder(f)
        self.here()
        self.put((HOME / "colab_worker.py").read_bytes(), "worker.py")
        rule = dict(silence_seconds=s["colab"]["silence_seconds"], silence_working=rules.silence_allowed(self.card, s["colab"]))
        rule.update(busy_below=s["busy_below"], total=s["colab"]["cards"][self.card]["vram"] * 1024)
        self.put(json.dumps(rule).encode(), "rule.json")
        run = [str(Path(sys.executable).with_name("colab.exe")), "exec", "-s", self.name, "--timeout", "0"]
        more = dict(stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, text=True, creationflags=subprocess.CREATE_NO_WINDOW)
        for _ in range(3):
            self.cell = subprocess.Popen(run, env={**os.environ, "PYTHONIOENCODING": "utf-8"}, **more)
            self.cell.stdin.write(START)
            self.cell.stdin.close()
            end = time.time() + 75
            while time.time() < end:
                time.sleep(4)
                if any(x.get("name") == "news.json" for x in self.ask("GET", "").get("content") or []):
                    self.opening = False
                    say(self.name, self.card, "is ready")
                    return
                if self.cell.poll() is not None:
                    break
            self.cell.kill()
        raise Trouble("the machine did not start working")

    def send(self, store, job):
        """Everything the job needs, then `go.json` as the very last file. A job that can resume also gets what it has already finished."""
        there, s = f"jobs/{job['id']}", settings()["colab"]
        done = Path(job["cwd"]) / job["fetch"]
        carry = [f for f in ([done] if done.is_file() else sorted(done.rglob("*"))) if f.is_file()] if job["can_resume"] and done.exists() else []
        more = f" and {len(carry)} finished files" if carry else ""
        store.set(job["id"], about=dict(phase="sending", parts_home=0, why=f"sending {job['megabytes']} MB{more} to a {self.card}"))
        self.folder(there)
        unwanted = lambda: bool(store.get(job["id"])["stop"])
        with tempfile.TemporaryDirectory() as t:
            whole = Path(t) / "send.zip"
            with zipfile.ZipFile(whole, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as z:
                for p in map(Path, job["send"]):
                    for f in [p] if p.is_file() else sorted(x for x in p.rglob("*") if x.is_file()):
                        z.write(f, f.relative_to(p.parent))
            self.put(whole, f"{there}/send.zip", unwanted)
            if carry:
                with zipfile.ZipFile(Path(t) / "carry.zip", "w", zipfile.ZIP_DEFLATED, compresslevel=1) as z:
                    for f in carry:
                        z.write(f, f.relative_to(job["cwd"]))
                self.put(Path(t) / "carry.zip", f"{there}/carry.zip", unwanted)
        expected = (job["minutes"] or 30) / s["cards"][self.card]["speed"]
        go = dict(command=job["colab"], fetch=job["fetch"], longest=job["longest"] or max(30, 3 * expected), vram=job["vram"], light=job["light"])
        go.update(done_files=job.get("done_files"), of=job.get("of"), save_every=s["save_every"] if job["can_resume"] else None)
        go["try"] = job["tries"] + job.get("machines_lost", 0) + 1
        self.put(json.dumps(go).encode(), f"{there}/go.json")
        store.set(job["id"], started=None, about=dict(phase="queued", why=f"is on the {self.card} and starts as soon as there is room"))
        say("job", job["id"], "is on", self.name, self.card)

    def bring_part(self, store, job, number, pieces):
        """Finished files of a job, also while it still runs. What is at home cannot be lost any more."""

        def piece(n):
            self.here()
            data = self.get(f"jobs/{job['id']}/out/{number}_{n}")
            if hashlib.sha256(data).hexdigest() != pieces[n]:
                raise Trouble(f"piece {n} of the results arrived damaged")
            return data

        with ThreadPoolExecutor(3) as pool:
            data = b"".join(pool.map(piece, range(len(pieces))))
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            z.extractall(job["cwd"])
            files = len(z.namelist())
        store.set(job["id"], about=dict(parts_home=number + 1, files_home=job.get("files_home", 0) + files))

    def finish(self, store, job, news):
        """The job has ended and all its files are at home."""
        try:
            (LOGS / f"job_{job['id']}_colab.log").write_bytes(self.get(f"jobs/{job['id']}/log.txt")[-2_000_000:])
        except Trouble:
            pass
        self.put(b"taken", f"jobs/{job['id']}/taken")
        card, minutes, code = settings()["colab"]["cards"][self.card], news["minutes"], news["code"]
        units = round(job.get("units", 0) + minutes / 60 * card["units"], 3)
        if job.get("move") and not job["stop"] and code != 0:
            rest = (
                (job["minutes"] or 30) * (1 - (job["progress"] or 0)) if job["progress"] else max(1, (job["minutes"] or 30) - minutes * card["speed"])
            )
            about = dict(
                phase=None, move=False, minutes=max(1, round(rest, 1)), units=units, why="moves to another card and goes on where it stopped"
            )
            store.set(job["id"], state="for colab", machine=None, started=None, about=about)
            return
        if code == 0 and not news["parts"] and not job.get("files_home"):
            code = 5  # the machine is deleted afterwards: a job whose results are not in the folder it named has not done its work
        nothing = "" if news["parts"] or job.get("files_home") else f"it left nothing in the folder {job['fetch']}, and only that folder comes home"
        about = dict(why=news.get("trouble") or nothing, units=units, card=self.card, on_colab=True, phase=None)
        store.set(job["id"], state="stopped" if job["stop"] else "done" if code == 0 else "failed", code=code, ended=time.time(), about=about)
        if code == 0 and news.get("alone") and job["minutes"] and minutes >= 2 and not job.get("machines_lost") and not job.get("units"):
            seen = store.note("speeds")[0] or {}  # what this card is really worth, for the next decisions
            store.note("speeds", {**seen, self.card: (seen.get(self.card, []) + [round(job["minutes"] / minutes, 3)])[-10:]})
        say("job", job["id"], "ended with code", code, f"after {minutes:.1f} min")

    def after_carrying(self, store, id, trouble):
        """Trouble with the files of one job is that job's own trouble. The machine and the other jobs on it go on."""
        if trouble is None:
            return
        if isinstance(trouble, Unwanted):
            store.set(id, state="stopped", code=130, ended=time.time(), about=dict(why="cancelled while its files were travelling"))
            say("job", id, "was cancelled while its files were travelling")
            return
        why, j = str(trouble)[:300] if isinstance(trouble, Trouble) else type(trouble).__name__, store.get(id)
        times = j.get("carry_troubles", 0) + 1
        say("job", id, "file trouble", times, "of 4:", why)
        if times < 4:  # sending starts again; results are fetched again
            phase = None if j.get("phase") == "sending" else j.get("phase")
            store.set(id, about=dict(carry_troubles=times, why=f"trouble with its files, once more: {why}", phase=phase))
        else:
            store.set(id, state="failed", code=1, ended=time.time(), about=dict(why=why))

    def patience(self, store):
        """Seconds without an answer after which the machine counts as lost. With jobs on it, as long as it goes on working by itself."""
        working = any(j["machine"] == self.name for j in store.those("on colab"))
        return max(240, rules.silence_allowed(self.card, settings()["colab"]) - 60) if working else 240

    def run(self):
        store, seen, told = Store(), time.time(), (None, time.time())
        carriers, moving = ThreadPoolExecutor(4), {}  # files travel beside the work, so the rented card does not stand still

        def carry(id, act, *more):
            def go():
                own = Store()
                try:
                    getattr(self, act)(own, own.get(id), *more)
                finally:
                    own.db.close()

            moving[id] = carriers.submit(go)

        try:
            if not self.taken_over:
                self.open()
                seen = time.time()
            while not self.closing:
                if time.time() - Machine.beat > 900:
                    raise Trouble("the keeper's main loop has stopped")
                try:
                    self.here()
                    news = json.loads(self.get("news.json", 3))
                    seen = time.time()
                except (Trouble, ValueError) as trouble:
                    if "is gone" in str(trouble) or time.time() - seen > self.patience(store):
                        raise Trouble(str(trouble) if "is gone" in str(trouble) else "the machine has not answered for too long")
                    time.sleep(6)
                    continue
                if news["at"] != told[0]:
                    told = (news["at"], time.time())
                elif time.time() - told[1] > (60 if self.taken_over and not self.seen["looks"] else 600):
                    raise Trouble("the program on the machine has stopped")
                self.note_use(news)
                mine = {j["id"]: j for j in store.those("on colab") if j["machine"] == self.name}
                for id, j in mine.items():
                    if id in moving:
                        if moving[id].done():
                            self.after_carrying(store, id, moving.pop(id).exception())  # the job itself is read again in the next round
                        continue
                    self.one_job(store, id, j, news["jobs"].get(str(id)), carry)
                for id, there in news["jobs"].items():  # nobody on this PC wants the result any more
                    if int(id) not in mine and there["state"] in ("running", "queued"):
                        self.put(b"stop", f"jobs/{id}/stop")
                time.sleep(5)
        except NoCard as trouble:
            self.no_card(store, trouble)
        except (Exception, SystemExit) as trouble:
            self.trouble = str(trouble)[:300] if isinstance(trouble, Trouble) else type(trouble).__name__
            say(self.name, "trouble:", self.trouble)
        finally:
            self.closing = True
            carriers.shutdown(wait=False, cancel_futures=True)
            self.give_back(store)

    def one_job(self, store, id, j, there, carry):
        """The next step for one job on this machine."""
        if not j.get("phase") or (j["phase"] == "sending" and there is None):
            return carry(id, "send")
        if there is None:
            return
        if there.get("progress") is not None and there["progress"] != j["progress"]:
            store.set(id, about=dict(progress=round(there["progress"], 3)))
        if there["state"] == "running" and j["phase"] == "queued":
            store.set(id, started=time.time(), about=dict(phase="running", why=f"running on a {self.card}"))
            say("job", id, "runs on", self.name, self.card)
        home = j.get("parts_home", 0)
        if len(there["parts"]) > home:
            carry(id, "bring_part", home, there["parts"][home])
        elif there["state"] == "ended":
            carry(id, "finish", there)
        elif (j["stop"] or j.get("move")) and j["phase"] in ("running", "queued"):
            self.put(b"stop", f"jobs/{id}/stop")
            store.set(id, about=dict(phase="stopping"))

    def note_use(self, news):
        working = [j for j in news["jobs"].values() if j["state"] == "running"]
        self.seen["looks"] += 1
        self.seen["working"] += bool(working)
        self.seen["vram"] = max(self.seen["vram"], news["vram"])
        if working and news["busy"] is not None:
            self.seen["busy"].append(news["busy"])
        self.busy = news["busy"]

    def no_card(self, store, trouble):
        self.trouble = str(trouble)[:300]
        if self.second:
            store.note("second_machine", dict(refused_at=time.time()))
            say(self.name, "Google gives no second machine now; one is used until tomorrow")
            return
        self.refused = (store.note("no_card")[0] or {}).get("times", 0) + 1
        wait = rules.ask_again(self.refused)
        store.note("no_card", dict(times=self.refused, until=time.time() + wait * 60))
        say(self.name, "trouble:", self.trouble, f"| asking again in {wait} min")

    def give_back(self, store):
        """Ends the machine, writes down what it cost, and puts its jobs back into the line."""
        try:
            self.put(b"stop", "stop")
        except (Exception, SystemExit):
            pass
        try:
            close_machines(self.name)
            say(self.name, f"is closed after {(time.time() - self.opened) / 60:.1f} min")
        except (Exception, SystemExit) as trouble:
            say(self.name, "COULD NOT BE CLOSED:", type(trouble).__name__)
            store.alarm("colab", f"the rented machine {self.name} could not be closed from here; it ends itself when it hears nothing")
        if self.seen["looks"]:  # was the money used well?
            k, n, open_for = settings()["colab"]["cards"][self.card], self.seen, (time.time() - self.opened) / 60
            past = dict(name=self.name, card=self.card, at=time.time(), minutes=round(open_for, 1), units=round(open_for / 60 * k["units"], 2))
            past.update(working=round(100 * n["working"] / n["looks"]), vram=round(n["vram"] / 1024, 1), of=k["vram"])
            past["busy"] = round(sum(n["busy"]) / len(n["busy"])) if n["busy"] else None
            store.note("machines_past", ((store.note("machines_past")[0] or []) + [past])[-60:])
            used = f"a job was running {past['working']}% of the time, its card was {past['busy']}% busy then"
            say(self.name, f"cost about {past['units']} units; {used}, highest memory {past['vram']} of {past['of']} GB")
        if self.cell and self.cell.poll() is None:
            self.cell.kill()
        for j in store.those("on colab"):
            if j["machine"] != self.name:
                continue
            back = dict(phase=None, move=False)
            if self.second and not self.seen["looks"]:
                store.set(j["id"], state="for colab", machine=None, started=None, about=dict(back, why="waits for a place on a rented machine"))
            elif self.refused:
                state, more = rules.after_refusal(j, self.refused, settings()["colab"], time.time())
                ended = dict(code=1, ended=time.time()) if state == "failed" else {}
                store.set(j["id"], state=state, machine=None, started=None, about=dict(back, **more), **ended)
            else:  # tried again on a new machine; what came home in the meantime is not done again
                lost = j.get("machines_lost", 0) + 1
                again = lost < (4 if j["can_resume"] else 2)
                ended = {} if again else dict(code=1, ended=time.time())
                about = dict(back, machines_lost=lost, why=f"its machine was lost: {self.trouble or 'the keeper stopped'}")
                store.set(j["id"], state="for colab" if again else "failed", machine=None, started=None, about=about, **ended)


def look(store, machines, s, money):
    """One round of decisions. Everything is decided by rules.py."""
    c, now = s["colab"], time.time()
    if c["machines_at_once"] == "auto":
        refused = (store.note("second_machine")[0] or {}).get("refused_at", 0)
        c["machines_at_once"] = 1 if now - refused < 86400 else 2
    units = rules.may_spend(money["units"], spent_today(store, machines, c, now), c)
    on = lambda m: [j for j in store.those("on colab") if j["machine"] == m.name]
    wish = store.note("wish")[0] or {}
    wish = wish.get("card") if now < wish.get("until", 0) else None
    with store.turn():  # a job may go back to this PC's own card at the same moment (follow_colab in runner.py)
        waiting = rules.in_order(store.those("for colab"))
        for m in machines:
            old = now - m.opened > c.get("longest_machine_hours", 1e9) * 3600
            m.draining = m.giving_up or old or rules.drains(m.facts(), waiting, machines, s, now)
        more = len(machines) < c["machines_at_once"]
        for job in list(waiting):
            if job["stop"]:
                store.set(job["id"], state="stopped", code=130, ended=now, about=dict(why="cancelled"))
                waiting.remove(job)
                continue
            by_size = sorted(machines, key=lambda m: c["cards"][m.card]["vram"])
            place = next((m for m in by_size if not rules.fits_on(job, m.facts(), on(m), s, more, now)), None)
            if place:
                store.set(
                    job["id"], state="on colab", machine=place.name, started=now, about=dict(phase=None, move=False, why=f"goes to a {place.card}")
                )
                waiting.remove(job)
                place.free_since = None
                continue
            card, why, _ = rules.card_to_rent(job["vram"], job["minutes"] or 30, rules.cards_for(job, money["cards"]), units, c, job["megabytes"])
            if not card and "would cost more" in why and money["units"] - c["units_never_spent"] > 1 and units < money["units"]:
                store.set(job["id"], about=dict(why=f"today's share of {c['most_units_a_day']} units is used up; it waits until tomorrow"))
                waiting.remove(job)
            elif not card:
                here = bool(job["command"]) and rules.can_ever_run_here(job, dict(store.note("live")[0] or dict(total=0)), s)
                ended = {} if here else dict(code=1, ended=now)
                store.set(job["id"], state="waiting" if here else "failed", about=dict(why=why, no_colab_until=now + 3600), **ended)
                waiting.remove(job)
        facts, there = [m.facts() for m in machines], {m.name: on(m) for m in machines}
        alone = [j for j in waiting if rules.rent_or_wait(j, facts, there, s, now)]
        why, card = "waits for a place on a rented machine", None
        if alone and now >= (store.note("no_card")[0] or {}).get("until", 0):  # else Google has just said no
            card, batch, why = rules.what_to_rent(alone, money["cards"], units, s, now, wish)
        if card:
            rent(store, machines, card, batch, why, money, c, now)
            waiting = [j for j in waiting if j not in batch]
        elif alone:
            for job in alone:
                if job["why"] != why and "Google has no free card" not in job["why"]:
                    store.set(job["id"], about=dict(why=why))
        for job in waiting:
            if job not in alone and job["why"] != "waits for a place on a rented machine":
                store.set(job["id"], about=dict(why="waits for a place on a rented machine"))
    for m in machines:
        jobs = on(m)
        if not jobs:
            m.free_since = m.free_since or now
            if now - m.free_since > c["close_when_idle"] * 60 or m.draining:
                m.closing = True  # nothing waits that fits here
            continue
        m.free_since = None
        change_card(store, m, jobs, waiting, money, units, s, now)
    store.note("machines", [m.facts() for m in machines if m.is_alive()])


def rent(store, machines, card, batch, why, money, c, now):
    most, wanted = max(j["vram"] for j in batch), c["cards"][card]
    can = lambda n, k: all(n in rules.cards_for(j, money["cards"]) for j in batch) and k["vram"] * 1024 >= most and k["units"] <= 4 * wanted["units"]
    others = sorted((n for n, k in c["cards"].items() if n != card and can(n, k)), key=lambda n: c["cards"][n]["units"])
    paid, _ = rules.paid_minutes(batch, card, c)
    numbers = ", ".join(str(j["id"]) for j in batch)
    m = Machine([card, *others], f"jobs {numbers}: {why}; about {paid:.0f} min and {paid / 60 * wanted['units']:.2f} units", second=bool(machines))
    machines.append(m)
    m.start()
    for job in batch:
        store.set(job["id"], state="on colab", machine=m.name, started=now, about=dict(phase=None, move=False, why=f"asking for a {card}"))


def change_card(store, m, jobs, waiting, money, units, s, now):
    """Moves the work of a machine to a bigger, faster or cheaper card when all that is counted together is worth it."""
    if now - m.opened < 180 or any(j.get("phase") not in ("running", "queued") or j.get("move") for j in jobs):
        return
    refused = [n for n, at in (store.note("refused_cards")[0] or {}).items() if now - at < 7200]
    found = rules.better_card(m.facts(), jobs, waiting, money["cards"], units, s, now, refused)
    if not found:
        return
    card, how, saved, sooner = found
    m.giving_up = True
    store.note(
        "wish", dict(card=card, until=now + 1800 + (max((rules.left(j, s["colab"]["cards"][m.card], s["colab"], now) or 0) for j in jobs) * 60))
    )
    say(f"{m.name}: the work moves from {m.card} to {card} ({how}); that saves {saved} units and {sooner} min")
    if how == "now":
        for j in jobs:
            store.set(j["id"], about=dict(move=True))


def take_over(store, machines):
    """Machines that went on working while this PC or the keeper before this one was down. Their jobs go on; all other old machines end."""
    known, mine = {m["name"]: m for m in store.note("machines")[0] or []}, store.those("on colab")
    for _, name in open_machines():
        if not name.startswith("pool-"):
            continue
        if name in known and not known[name]["opening"] and any(j["machine"] == name for j in mine):
            m = Machine([known[name]["card"]], "", known=known[name])
            machines.append(m)
            for j in mine:
                if j["machine"] == name and j.get("phase") in ("sending", "stopping"):  # that step died with the old keeper
                    store.set(j["id"], about=dict(phase=None if j["phase"] == "sending" else "running"))
            m.start()
        else:
            say("closed a machine that was left behind:", close_machines(name))
    for j in mine:
        if j["machine"] not in [m.name for m in machines]:
            about = dict(phase=None, move=False, why="its rented machine is gone; starts again on another")
            store.set(j["id"], state="for colab", machine=None, started=None, about=about)
            say("job", j["id"], "goes back into the line")


def keep():
    lock = measure.Turn(KEEPER)
    if not lock.take():
        return 0
    store, machines, quiet, money, asked, wrong = Store(), [], None, None, 0, None
    me = measure.programs()[os.getpid()]["started"]
    say("the keeper starts")
    try:
        while True:
            Machine.beat = time.time()
            store.note("keeper", dict(pid=os.getpid(), born=me))
            try:
                if money is None:
                    take_over(store, machines)
                if time.time() - asked > 60:
                    money, asked, wrong = account(store), time.time(), None
            except (Exception, SystemExit) as trouble:  # no internet for a moment must not end machines that work
                wrong = wrong or time.time()
                if time.time() - wrong > 600 and not machines:
                    raise Trouble(f"Google cannot be reached ({type(trouble).__name__}); the sign-in may have ended") from None
                say("Google does not answer:", type(trouble).__name__)
                time.sleep(15)
                if money is None:
                    continue
                asked = time.time()
            for m in [m for m in machines if not m.is_alive()]:
                machines.remove(m)
            s = store.speeds(settings())
            look(store, machines, s, money)
            if money["units"] < s["colab"]["units_never_spent"] and machines:
                say("the units are used up to the reserve; closing")
                for m in machines:
                    m.closing = True
            quiet = None if machines or store.those("for colab", "on colab") else quiet or time.time()
            if quiet and time.time() - quiet > 15:
                return 0
            time.sleep(4)
    except (Exception, SystemExit) as trouble:
        why = str(trouble)[:200] if isinstance(trouble, Trouble) else type(trouble).__name__
        say("the keeper stops:", why)
        for m in machines:
            m.closing = True
        for m in machines:
            m.join(90)
        for j in store.those("for colab", "on colab"):  # a job that can also run here goes back to the line of this PC
            here = bool(j["command"])
            about = dict(why=f"Colab cannot be used now: {why}", no_colab_until=time.time() + 1800, phase=None)
            store.set(j["id"], state="waiting" if here else "failed", machine=None, about=about, **({} if here else dict(code=1, ended=time.time())))
        return 1
    finally:
        for m in machines:
            m.closing = True
        for m in machines:
            m.join(90)
        try:
            left = close_machines("pool-")
            say("closed at the end:", left) if left else None
            account(store)
        except (Exception, SystemExit) as trouble:
            say("last check failed:", type(trouble).__name__)
        store.note("machines", [])
        say("the keeper ends")
        lock.release()


def main(act):
    if act == "keep":
        return keep()
    if act == "log":  # what a job on a rented machine has said so far
        j, m = Store().get(int(sys.argv[2])), Machine.__new__(Machine)
        threading.Thread.__init__(m)
        m.name, m.heard = j["machine"], time.time()
        try:
            print(m.get(f"jobs/{j['id']}/log.txt", 3).decode("utf8", "replace")[-6000:])
        except Trouble as trouble:
            print(f"nothing to read yet: {trouble}")
        return 0
    if act == "close":
        print("closed:", ", ".join(close_machines()) or "nothing was open")
    a = account(Store())
    now = f"{a['units']:.2f} units left, {a['machines_open']} machines open, {a['units_an_hour_now']:.2f} units an hour now"
    print(f"{now}; cards you may rent: {', '.join(a['cards'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main((sys.argv[1:] or ["account"])[0]))
