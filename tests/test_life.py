"""Real programs in private queues. Memory shortage, a dead guard and a restarted PC are pretended through files in the queue's own folder, so this PC
is never made short of memory and the real queue is never touched.   python -X utf8 tests/test_life.py [name of one test]"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HOME = Path(__file__).resolve().parents[1]
PLENTY = dict(
    ram=16000,
    ram_free=12000,
    commit=48000,
    commit_free=30000,
    commit_room=0,
    locked=200,
    pages_in=0,
    total=8188,
    used=300,
    busy=10,
    hot=50,
    asleep=False,
)
COUNT = """
import os, sys, time
from pathlib import Path
out = Path(sys.argv[1]); out.mkdir(exist_ok=True)
for n in range(int(sys.argv[2])):
    if (out / f"{n}.txt").exists(): continue
    (out / f"{n}.txt").write_text(os.environ.get("GPU_POOL_TRY", "?")); time.sleep(float(sys.argv[3]))
"""


class Queue:
    """A queue of its own, with a pretended PC."""

    def __init__(self, name, **settings):
        self.folder = Path(tempfile.mkdtemp(prefix=f"gpu_pool_{name}_"))
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GPU_POOL")} | {"GPU_POOL_STATE": str(self.folder)}
        (self.folder / "settings.test.json").write_text(json.dumps(dict(other_lock="", make_room=False, colab=dict(python="")) | settings))
        (self.folder / "count.py").write_text(COUNT)
        self.pretend()

    def pretend(self, jobs=None, **live):
        part = self.folder / "pretend.part"
        part.write_text(json.dumps(dict(live={**PLENTY, **live}, jobs=jobs or {})))
        for _ in range(20):
            try:
                return os.replace(part, self.folder / "pretend.json")
            except PermissionError:
                time.sleep(0.05)

    def pool(self, *words, timeout=100):
        return subprocess.run(
            [sys.executable, "-X", "utf8", str(HOME / "gpu_pool.py"), *map(str, words)],
            env=self.env,
            cwd=self.folder,
            capture_output=True,
            text=True,
            encoding="utf8",
            timeout=timeout,
        )

    def submit(self, *words):
        r = self.pool("submit", *words)
        assert "is in the queue" in r.stdout, r.stdout + r.stderr
        return int(r.stdout.split("number ")[-1].split(" ")[0])

    def python(self, code, *more):
        return ["--", sys.executable, "-c", code, *more]

    def job(self, id):
        run = "import store, json, sys; j = store.Store().get(int(sys.argv[1])); j and j.update(about=None, env=None); print(json.dumps(j or None))"
        r = subprocess.run(
            [sys.executable, "-X", "utf8", "-c", run, str(id)], env=self.env, cwd=HOME, capture_output=True, text=True, encoding="utf8"
        )
        return json.loads(r.stdout)

    def until(self, id, true, seconds=40):
        end = time.time() + seconds
        while time.time() < end:
            j = self.job(id)
            if j and true(j):
                return j
            time.sleep(0.4)
        raise AssertionError(f"did not happen in {seconds} s: {j}\n{self.log(id)}\n{(self.folder / 'logs' / 'guard.log').read_text('utf8')[-2000:]}")

    def log(self, id):
        f = self.folder / "logs" / f"job_{id}.log"
        return f.read_text("utf8", "replace") if f.exists() else ""

    def guard(self):
        return int((self.folder / "logs" / "guard.log").read_text("utf8").split("(program ")[-1].split(")")[0])

    def close(self):
        for id in range(1, 20):
            try:
                if not (j := self.job(id)):
                    break
                if j["state"] in ("running", "waiting"):
                    self.pool("cancel", id)
            except ValueError:
                break
        kill(self.guard())
        for _ in range(20):
            shutil.rmtree(self.folder, ignore_errors=True)
            if not self.folder.exists():
                return
            time.sleep(0.2)


def kill(pid):
    subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True)


def alive(pid):
    return str(pid) in subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True).stdout


class Life(unittest.TestCase):
    def queue(self, name, **settings):
        q = Queue(name, **settings)
        self.addCleanup(q.close)
        return q

    def test_eight_ask_at_the_same_moment_and_two_have_room(self):
        q = self.queue("race")
        q.pretend(ram_free=1000 + 2 * 1024 + 100)
        q.pool("status")
        code = f"import time, os; f = open(r'{q.folder}/times_' + str(os.getpid()), 'w'); f.write(str(time.time()) + ' '); f.flush(); time.sleep(1.5); f.write(str(time.time()))"
        with ThreadPoolExecutor(8) as many:
            codes = list(
                many.map(lambda n: q.pool("run", "--vram", 0, "--ram", 1, "--cores", 1, "--name", f"r{n}", *q.python(code)).returncode, range(8))
            )
        times = [tuple(map(float, f.read_text().split())) for f in q.folder.glob("times_*")]
        most = max(sum(a <= t < b for a, b in times) for t, _ in times)
        self.assertEqual((codes, len(times)), ([0] * 8, 8))
        self.assertLessEqual(most, 2)
        self.assertEqual(most, 2, "the room was not used")

    def test_a_job_that_grows_is_held_still_and_goes_on(self):
        q = self.queue("grow")
        out = q.folder / "out"
        id = q.submit(
            "--vram", 0, "--ram", 0.2, "--longest", 0.4, "--done-files", "out/*.txt", "--of", 30, "--", sys.executable, "count.py", out, 30, 0.2
        )
        q.until(id, lambda j: j["state"] == "running" and len(list(out.glob("*.txt"))) >= 3)
        q.pretend({id: dict(ram_now=2500)}, ram_free=450)
        q.until(id, lambda j: j["frozen"])
        time.sleep(1)
        there = len(list(out.glob("*.txt")))
        time.sleep(3)
        self.assertEqual(len(list(out.glob("*.txt"))), there, "it worked while it was held")
        other = q.submit("--vram", 0, "--ram", 0.1, *q.python("pass"))
        self.assertIn("held still", q.until(other, lambda j: j["why"])["why"])
        q.pretend({id: dict(ram_now=100)}, ram_free=9000)
        j = q.until(id, lambda j: j["state"] == "done", 60)
        self.assertEqual((j["code"], j["tries"], len(list(out.glob("*.txt")))), (0, 0, 30))
        self.assertEqual({f.read_text() for f in out.glob("*.txt")}, {"1"}, "nothing may be done twice")
        q.until(other, lambda j: j["state"] == "done")

    def test_a_dry_pc_sends_a_job_back_and_it_resumes_with_its_real_need(self):
        q = self.queue("dry")
        out = q.folder / "out"
        id = q.submit("--vram", 1, "--ram", 0.2, "--can-resume", "--", sys.executable, "count.py", out, 40, 0.2)
        q.until(id, lambda j: j["state"] == "running" and len(list(out.glob("*.txt"))) >= 5)
        q.pretend({id: dict(ram_now=3000, vram_now=1500)}, ram_free=200, commit_free=1000)
        j = q.until(id, lambda j: j["state"] == "waiting" and j["tries"] == 1)
        self.assertGreaterEqual(j["ram"], 3300)
        self.assertGreaterEqual(j["vram"], 1650)
        q.pretend()
        j = q.until(id, lambda j: j["state"] == "done", 60)
        tries = [f.read_text() for f in out.glob("*.txt")]
        self.assertEqual((len(tries), set(tries), j["code"]), (40, {"1", "2"}, 0))
        self.assertIn("goes on where it stopped", q.log(id))

    def test_a_job_that_may_start_only_once_is_not_repeated(self):
        q = self.queue("once")
        id = q.submit("--vram", 0, "--ram", 0.2, "--once", *q.python("import time; time.sleep(60)"))
        q.until(id, lambda j: j["state"] == "running" and j["ram_now"])
        q.pretend({id: dict(ram_now=3000, commit_now=4000)}, ram_free=200, commit_free=1000)
        j = q.until(id, lambda j: j["state"] == "failed")
        self.assertEqual((j["code"], j["tries"]), (75, 0))

    def test_a_closed_window_gives_its_place_back_and_leaves_no_program(self):
        q = self.queue("closed")
        file = q.folder / "pid"
        code = f"import os, time; open(r'{file}', 'w').write(str(os.getpid())); time.sleep(90)"
        window = subprocess.Popen(
            [sys.executable, "-X", "utf8", str(HOME / "gpu_pool.py"), "run", "--vram", "6", *q.python(code)],
            env=q.env,
            cwd=q.folder,
            stdout=subprocess.DEVNULL,
        )
        q.until(1, lambda j: j["state"] == "running" and file.exists() and file.read_text())
        next_one = q.submit("--vram", 6, *q.python("pass"))
        q.until(next_one, lambda j: j["why"])
        window.kill()
        q.until(next_one, lambda j: j["state"] == "done")
        self.assertEqual(q.job(1)["state"], "lost")
        self.assertFalse(alive(int(file.read_text())))

    def test_a_held_job_wakes_up_when_the_guard_dies(self):
        q = self.queue("noguard")
        out = q.folder / "out"
        id = q.submit("--vram", 0, "--ram", 0.2, "--", sys.executable, "count.py", out, 15, 0.2)
        q.until(id, lambda j: j["state"] == "running" and list(out.glob("*.txt")))
        q.pretend({id: dict(ram_now=2500)}, ram_free=450)
        q.until(id, lambda j: j["frozen"])
        first = q.guard()
        q.pretend()
        kill(first)
        self.assertEqual(q.until(id, lambda j: j["state"] == "done", 75)["code"], 0)
        q.pool("status")
        self.assertNotEqual(q.guard(), first)

    def test_after_a_restart_of_the_pc_a_submitted_job_goes_on(self):
        q = self.queue("restart")
        out = q.folder / "out"
        id = q.submit("--vram", 1, "--can-resume", "--", sys.executable, "count.py", out, 30, 0.2)
        run = q.submit("--vram", 1, "--ram", 1, "--project", "other", *q.python("pass"))
        q.until(id, lambda j: j["state"] == "running" and len(list(out.glob("*.txt"))) >= 5)
        old = "import store, sys; store.Store().set(int(sys.argv[1]), about=dict(boot=1))"
        subprocess.run([sys.executable, "-c", old, str(id)], env=q.env, cwd=HOME, check=True)
        kill(q.job(id)["pid"])
        j = q.until(id, lambda j: j["state"] == "done", 60)
        self.assertEqual((j["crashes"], len(list(out.glob("*.txt")))), (1, 30))
        self.assertIn("restarted", (q.folder / "logs" / "guard.log").read_text("utf8"))
        q.until(run, lambda j: j["state"] == "done")

    def test_a_job_that_runs_out_of_memory_itself_gets_more_once(self):
        q = self.queue("own")
        id = q.submit("--vram", 0, "--ram", 1, *q.python("print('MemoryError: no room'); raise SystemExit(3)"))
        j = q.until(id, lambda j: j["state"] == "failed")
        self.assertEqual((j["tries"], j["code"]), (1, 3))
        self.assertGreater(j["ram"], 1200)

    def test_one_job_cannot_take_the_last_promised_memory(self):
        q = self.queue("fence")
        q.pretend(commit_free=30000)
        code = "import time\nkeep = [bytearray(50 << 20)]\ntime.sleep(12)\ntry:\n    for n in range(40): keep.append(bytearray(50 << 20))\n    print('took everything')\nexcept MemoryError: print('stopped at', len(keep) * 50)"
        id = q.submit("--vram", 0, "--ram", 0.2, *q.python(code))
        q.until(id, lambda j: j["state"] == "running" and j["commit_now"] > 40)
        q.pretend(commit_free=1600, commit_room=0, ram_free=1500)  # little is left: the others must not starve
        j = q.until(id, lambda j: j["state"] in ("done", "failed"), 60)
        self.assertIn("stopped at", q.log(id))
        self.assertEqual(j["code"], 0)

    def test_a_render_takes_turns_with_another_program_that_has_its_own_lock(self):
        name = f"Local\\gpu_pool_test_{os.getpid()}"
        q = self.queue("lock", other_lock=name)
        hold = f"import sys, time; sys.path.insert(0, r'{HOME}'); import measure; t = measure.Turn({name!r}); print(t.take(), flush=True); time.sleep(90)"
        other = subprocess.Popen([sys.executable, "-c", hold], stdout=subprocess.PIPE, text=True, env=q.env)
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        self.assertEqual(other.stdout.readline().strip(), "True")
        self.addCleanup(other.stdout.close)
        id = q.submit("--vram", 2, *q.python("pass"))
        light = q.submit("--vram", 1, "--light", *q.python("pass"))
        q.until(light, lambda j: j["state"] == "done")
        self.assertEqual(q.job(id)["state"], "waiting", "it did not wait for the other program")
        other.kill()  # also a program that crashes gives its lock back
        q.until(id, lambda j: j["state"] == "done")

    def test_an_idle_program_gives_back_memory_and_keeps_its_data(self):
        """The guard's own code, but it is shown only one program, so nothing else on this PC is touched."""
        q = self.queue("room", make_room=True)
        q.pool("status")
        code = "import sys; b = bytearray(300 << 20)\nfor i in range(0, len(b), 4096): b[i] = 7\nprint('ready', flush=True); sys.stdin.readline(); print(sum(b[::4096]) == 7 * (len(b) // 4096))"
        idle = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(idle.kill)
        idle.stdout.readline()
        run = (
            "import sys, time, guard, measure, store; pid = int(sys.argv[1]); g = guard.Guard(store.Store()); only = lambda: {pid: measure.programs()[pid]};"
            "s = store.settings(); t = time.time(); before = only()[pid]['whole']; live = dict(ram_free=500, at=t);"
            "g.make_room(s, live, only()); middle = only()[pid]['whole']; g.make_room(s, {**live, 'at': t + 11}, only()); print(before, middle, only()[pid]['whole'])"
        )
        r = subprocess.run([sys.executable, "-c", run, str(idle.pid)], env=q.env, cwd=HOME, capture_output=True, text=True, timeout=60)
        before, middle, after = map(float, r.stdout.strip().split("\n")[-1].split())
        self.assertGreater(before, 290, r.stderr)
        self.assertGreater(middle, 290)
        self.assertLess(after, 60)
        self.assertEqual(idle.communicate("go\n", timeout=30)[0].strip(), "True")

    def test_a_broken_new_version_does_not_replace_the_guard_and_a_good_one_does(self):
        q = self.queue("code")
        code = q.folder / "code"
        code.mkdir()
        for f in [*HOME.glob("*.py"), HOME / "settings.json"]:
            shutil.copy2(f, code / f.name)
            os.utime(code / f.name, (time.time() - 100,) * 2)
        guard = subprocess.Popen(
            [sys.executable, "-X", "utf8", str(code / "guard.py")],
            env=q.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf8",
        )
        self.addCleanup(guard.kill)
        self.addCleanup(guard.stdout.close)
        self.assertIn("the guard starts", guard.stdout.readline())
        old, rules = time.time() - 20, code / "rules.py"
        good = rules.read_text("utf8")
        rules.write_text(good + "\nno_such_name\n", "utf8")
        os.utime(rules, (old, old))
        self.assertIn("the old one goes on: NameError", guard.stdout.readline())
        self.assertIsNone(guard.poll())
        rules.write_text(good + "\n# better\n", "utf8")
        os.utime(rules, (old + 5, old + 5))
        self.assertIn("the guard starts again", guard.stdout.readline())
        self.assertEqual(guard.wait(20), 0)
        log = q.folder / "logs" / "guard.log"
        for _ in range(60):
            if log.exists() and "the guard starts" in log.read_text("utf8"):
                break
            time.sleep(0.3)
        self.assertNotEqual(q.guard(), guard.pid)

    def test_small_things(self):
        q = self.queue("small")
        self.assertEqual(q.pool("run", "--vram", 0, *q.python("raise SystemExit(7)")).returncode, 7)
        self.assertEqual(q.pool("run", "--vram", 0, "--", "no_such_program_at_all").returncode, 127)
        self.assertEqual(q.pool("run", "--vram", 0, "--longest", 0.03, *q.python("import time; time.sleep(60)")).returncode, 124)
        self.assertIn("can never fit", q.pool("run", "--vram", 30, *q.python("pass")).stderr)
        self.assertIn("which number", q.pool("wait", 999).stderr)
        inner = f"import subprocess, sys; sys.exit(subprocess.run([sys.executable, r'{HOME / 'gpu_pool.py'}', 'run', '--vram', '6', '--', sys.executable, '-c', 'raise SystemExit(9)']).returncode)"
        r = q.pool("run", "--vram", 6, *q.python(inner))
        self.assertEqual(r.returncode, 9, r.stdout + r.stderr)
        id = q.submit("--vram", 0, "--minutes", 1, *q.python("import time; time.sleep(60)"))
        q.until(id, lambda j: j["state"] == "running")
        self.assertEqual(q.pool("wait", id, "--for", 0.02).returncode, 75)
        q.pool("cancel", id)
        self.assertEqual(q.pool("wait", id).returncode, 130)
        self.assertEqual(json.loads(q.pool("status", "--json").stdout)["live"]["total"], 8188)


if __name__ == "__main__":
    names = [n for n in dir(Life) if n.startswith("test_") and (len(sys.argv) < 2 or sys.argv[1] in n)]

    def one(name):
        result = unittest.TestResult()
        began = time.time()
        Life(name).run(result)
        wrong = result.failures + result.errors
        print(f"{'ok  ' if not wrong else 'FAIL'} {time.time() - began:5.1f} s  {name}" + "".join(f"\n{text}" for _, text in wrong), flush=True)
        return not wrong

    with ThreadPoolExecutor(5) as several:  # they mostly sleep; five at a time stay small
        sys.exit(0 if all(list(several.map(one, names))) else 1)
