"""What happens when the files of one Colab job have trouble. Nothing is rented and nothing is sent: python tests/test_keeper.py (with the Python of the colab tool)"""

import sys
from pathlib import Path

HOME = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HOME))


import hashlib, io, tempfile, threading, time, unittest, zipfile
from pathlib import Path
import colab_keeper as k
from store import Store


class TwoJobs(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.store = Store(Path(self.folder.name) / "t.db")
        self.machine = k.Machine.__new__(k.Machine)
        threading.Thread.__init__(self.machine)
        self.machine.name = "pool-test"
        cols = [r[1] for r in self.store.db.execute("pragma table_info(jobs)")]
        self.ids = []
        for n in range(2):
            values = dict(state="on colab", machine="pool-test", about="{}", stop=0, asked=time.time())
            values = {a: b for a, b in values.items() if a in cols}
            self.ids.append(
                self.store.db.execute(
                    f"insert into jobs ({','.join(values)}) values ({','.join('?' * len(values))})", tuple(values.values())
                ).lastrowid
            )

    def tearDown(self):
        self.store.db.close()
        self.folder.cleanup()


class OneJobsTrouble(TwoJobs):
    def test_a_broken_upload_is_sent_again_and_the_other_job_is_not_touched(self):
        a, b = self.ids
        self.store.set(a, about=dict(phase="sending"))
        self.store.set(b, about=dict(phase="running"))
        before = self.store.get(b)
        self.machine.after_carrying(self.store, a, k.Trouble("PUT jobs/1/send.zip: ConnectionError"))
        j = self.store.get(a)
        self.assertEqual((j["state"], j["phase"], j["carry_troubles"]), ("on colab", None, 1))
        self.assertEqual(self.store.get(b), before)

    def test_after_four_times_only_this_job_fails(self):
        a, b = self.ids
        self.store.set(b, about=dict(phase="running"))
        before = self.store.get(b)
        for _ in range(4):
            self.store.set(a, about=dict(phase="sending"))
            self.machine.after_carrying(self.store, a, k.Trouble("no way through"))
        self.assertEqual(self.store.get(a)["state"], "failed")
        self.assertEqual(self.store.get(b), before)

    def test_results_that_did_not_arrive_are_fetched_again(self):
        a = self.ids[0]
        self.store.set(a, about=dict(phase="running"))
        self.machine.after_carrying(self.store, a, k.Trouble("part 3 arrived damaged"))
        self.assertEqual((self.store.get(a)["state"], self.store.get(a)["phase"]), ("on colab", "running"))

    def test_cancelled_while_sending(self):
        a = self.ids[0]
        self.machine.heard = time.time()
        asked = []
        self.machine.ask = lambda *x, **y: asked.append(1)
        file = Path(self.folder.name) / "big"
        file.write_bytes(b"0" * (k.PIECE * 5))
        with self.assertRaises(k.Unwanted):
            self.machine.put(file, "x", lambda: len(asked) >= 2)
        self.assertEqual(len(asked), 2)
        self.machine.after_carrying(self.store, a, k.Unwanted())
        self.assertEqual(self.store.get(a)["state"], "stopped")

    def test_no_trouble(self):
        a = self.ids[0]
        before = self.store.get(a)
        self.machine.after_carrying(self.store, a, None)
        self.assertEqual(self.store.get(a), before)


class Pretend:
    """Looks like a rented machine, rents nothing."""

    made = []

    def __init__(self, cards, reason, known=None, second=False):
        self.name, self.cards, self.card, self.reason, self.second = f"pool-{len(Pretend.made)}", cards, cards[0], reason, second
        self.closing, self.busy, self.free_since, self.opening, self.draining, self.giving_up = False, None, None, True, False, False
        self.opened = time.time()
        if known:
            self.name, self.card, self.opened, self.opening = known["name"], known["card"], known["opened"], False
        Pretend.made.append(self)

    def start(self):
        pass

    def is_alive(self):
        return True

    facts = k.Machine.facts


class Renting(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.store = Store(Path(self.folder.name) / "t.db")
        self.real, k.Machine = k.Machine, Pretend
        Pretend.made = []
        self.machines = []
        self.s = k.settings()
        self.s["colab"]["machines_at_once"] = 1
        self.money = dict(units=190, cards=list(self.s["colab"]["cards"]))

    def tearDown(self):
        k.Machine = self.real
        self.store.db.close()
        self.folder.cleanup()

    def ask(self, gb, minutes=2, light=True, ago=5, **more):
        id = self.store.add(
            "x",
            "test",
            "for colab",
            1,
            1,
            dict(vram=int(gb * 1024), ram=500, minutes=minutes, light=light, colab="x", command=[], cards=[], megabytes=1, **more),
        )
        self.store.set(id, asked=time.time() - ago)
        return id

    def look(self):
        k.look(self.store, self.machines, self.s, self.money)

    def state(self, id):
        j = self.store.get(id)
        return j["state"], j["machine"]

    def test_small_jobs_are_collected_and_share_one_machine(self):
        a = self.ask(4)
        self.look()
        self.assertEqual((self.state(a), len(Pretend.made)), (("for colab", None), 0))
        self.assertIn("collects jobs", self.store.get(a)["why"])
        more = [self.ask(4), self.ask(4), self.ask(4), self.ask(4), self.ask(4)]
        self.look()
        self.assertEqual(len(Pretend.made), 1)
        self.assertEqual({self.state(i) for i in (a, *more)}, {("on colab", "pool-0")})

    def test_a_late_job_joins_the_open_machine_and_nothing_else_is_rented(self):
        a = self.ask(3, minutes=60, light=False)
        self.look()
        self.assertEqual(self.state(a), ("on colab", "pool-0"))
        b = self.ask(3, minutes=60, light=False)
        self.look()
        self.assertEqual(self.state(b), ("for colab", None))
        self.machines[0].opening = False
        self.look()
        self.assertEqual(self.state(b), ("on colab", "pool-0"))
        self.assertEqual(len(Pretend.made), 1)

    def test_after_the_waiting_time_one_job_is_enough(self):
        a = self.ask(3, ago=700)
        self.look()
        self.assertEqual(self.state(a), ("on colab", "pool-0"))
        self.assertIn(Pretend.made[0].card, ("T4", "L4"))

    def test_a_cancelled_job_rents_nothing(self):
        a = self.ask(3, ago=700)
        self.store.set(a, stop=1)
        self.look()
        self.assertEqual((self.state(a)[0], len(Pretend.made)), ("stopped", 0))

    def test_an_impossible_job_fails_with_the_reason(self):
        a = self.ask(200, ago=700)
        self.look()
        self.assertEqual(self.state(a)[0], "failed")
        self.assertIn("no Colab card", self.store.get(a)["why"])

    def test_an_empty_machine_is_closed(self):
        a = self.ask(3, ago=700)
        self.look()
        self.machines[0].opening = False
        self.store.set(a, state="done")
        self.look()
        self.machines[0].free_since -= 60
        self.look()
        self.assertTrue(self.machines[0].closing)

    # one day's share, a second machine, moving
    def open_with(self, *jobs, card="T4", minutes_ago=30):
        m = Pretend([card], "test")
        m.opening, m.opened = False, time.time() - minutes_ago * 60
        self.machines.append(m)
        for id in jobs:
            self.store.set(id, state="on colab", machine=m.name, started=time.time() - 600, about=dict(phase="running"))
        return m

    def test_nothing_is_rented_when_the_share_of_the_day_is_used_up(self):
        self.store.note("machines_past", [dict(units=self.s["colab"]["most_units_a_day"], at=time.time() - 3600)])
        a = self.ask(3, minutes=60, light=False, ago=7000)
        self.look()
        self.assertEqual((self.state(a), len(Pretend.made)), (("for colab", None), 0))
        self.assertIn("today's share", self.store.get(a)["why"])

    def test_a_long_line_rents_a_second_machine_but_not_after_a_refusal(self):
        self.s["colab"]["machines_at_once"] = "auto"
        m = self.open_with(self.ask(3, minutes=60, light=False), self.ask(3, minutes=60, light=False))
        new = [self.ask(3, minutes=60, light=False, ago=900) for _ in range(3)]
        self.store.note("second_machine", dict(refused_at=time.time() - 3600))
        self.look()
        self.assertEqual(self.machines, [m])
        for id in new:
            self.store.set(id, state="for colab", machine=None)
        self.store.note("second_machine", dict(refused_at=0))
        self.s["colab"]["machines_at_once"] = "auto"
        self.look()
        self.assertEqual(len(self.machines), 2)
        self.assertTrue(self.machines[1].second)

    def test_work_moves_to_a_faster_card_once_and_is_not_moved_back(self):
        a = self.ask(6, minutes=90, light=False, can_resume=True)
        m = self.open_with(a)
        self.store.set(a, about=dict(progress=0.1))
        [self.ask(6, minutes=90, light=False, ago=100) for _ in range(4)]
        self.look()
        self.assertFalse(m.giving_up)  # the files of the jobs that have just joined are still travelling
        for j in self.store.those("on colab"):
            self.store.set(j["id"], about=dict(phase="running" if j["id"] == a else "queued", can_resume=True))
        self.look()
        self.assertTrue(m.giving_up, [(j["id"], j["state"], j["why"]) for j in self.store.those("on colab", "for colab")])
        self.assertTrue(self.store.get(a)["move"])
        card = self.store.note("wish")[0]["card"]
        self.assertNotEqual(card, "T4")
        self.look()
        self.assertEqual(len(self.machines), 1)  # the old one ends first
        self.machines.clear()
        self.store.set(a, state="for colab", machine=None, about=dict(move=False))
        self.look()
        self.assertEqual(self.machines[0].card, card)

    def test_after_a_restart_working_machines_are_taken_over_and_others_closed(self):
        a, b = self.ask(3), self.ask(3)
        self.store.set(a, state="on colab", machine="pool-aa", about=dict(phase="sending"))
        self.store.set(b, state="on colab", machine="pool-gone", about=dict(phase="running"))
        keep = dict(name="pool-aa", card="L4", opened=time.time() - 900, opening=False)
        self.store.note("machines", [keep])
        closed, real = [], (k.open_machines, k.close_machines)
        k.open_machines, k.close_machines = (
            lambda: [("x1", "pool-aa"), ("x2", "pool-old"), ("x3", "mine")],
            lambda only=None: closed.append(only) or [only],
        )
        try:
            k.take_over(self.store, self.machines)
        finally:
            k.open_machines, k.close_machines = real
        self.assertEqual(([m.name for m in self.machines], self.machines[0].card, closed), (["pool-aa"], "L4", ["pool-old"]))
        self.assertEqual((self.state(a), self.store.get(a)["phase"]), (("on colab", "pool-aa"), None))
        self.assertEqual(self.state(b), ("for colab", None))


class Bringing(TwoJobs):
    """What is at home cannot be lost any more."""

    def setUp(self):
        super().setUp()
        self.home = Path(self.folder.name) / "project"
        self.home.mkdir()
        self.there, self.stopped = {}, []
        self.machine.card, self.machine.heard, self.machine.refused, self.machine.second = "T4", time.time() + 999, 0, False
        self.machine.opened, self.machine.trouble, self.machine.cell = time.time(), "", None
        self.machine.seen = dict(looks=1, working=1, busy=[50], vram=1000)
        self.machine.get = lambda remote, tries=5: self.there[remote]
        self.machine.put = lambda data, remote, unwanted=None: self.stopped.append(remote)
        self.job = self.ids[0]
        self.store.set(
            self.job,
            about=dict(
                cwd=str(self.home), fetch="out", can_resume=True, minutes=10, vram=1000, ram=100, light=False, colab="x", command=[], cards=[]
            ),
        )

    def part(self, number, **files):
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w") as z:
            for name, text in files.items():
                z.writestr(f"out/{name}", text)
        self.there[f"jobs/{self.job}/out/{number}_0"] = data.getvalue()
        return [hashlib.sha256(data.getvalue()).hexdigest()]

    def test_parts_come_home_while_it_still_runs(self):
        for n in range(2):
            self.machine.bring_part(self.store, self.store.get(self.job), n, self.part(n, **{f"f{n}": "x"}))
        self.assertEqual(sorted(p.name for p in (self.home / "out").iterdir()), ["f0", "f1"])
        self.assertEqual((self.store.get(self.job)["parts_home"], self.store.get(self.job)["files_home"]), (2, 2))

    def test_a_damaged_part_is_not_used(self):
        self.part(0, f="x")
        with self.assertRaises(k.Trouble):
            self.machine.bring_part(self.store, self.store.get(self.job), 0, ["0" * 64])
        self.assertFalse((self.home / "out").exists())

    def test_a_job_that_left_nothing_has_failed(self):
        self.there[f"jobs/{self.job}/log.txt"] = b"hello"
        k.LOGS, logs = Path(self.folder.name), k.LOGS
        try:
            self.machine.finish(self.store, self.store.get(self.job), dict(minutes=3, code=0, parts=[], alone=True))
        finally:
            k.LOGS = logs
        j = self.store.get(self.job)
        self.assertEqual((j["state"], j["code"]), ("failed", 5))

    def test_a_moved_job_goes_back_into_the_line_with_what_is_left(self):
        self.there[f"jobs/{self.job}/log.txt"] = b""
        k.LOGS, logs = Path(self.folder.name), k.LOGS
        self.store.set(self.job, about=dict(move=True, minutes=100, progress=0.4))
        try:
            self.machine.finish(self.store, self.store.get(self.job), dict(minutes=20, code=-15, parts=[["x"]], alone=True))
        finally:
            k.LOGS = logs
        j = self.store.get(self.job)
        self.assertEqual((j["state"], j["machine"], j["minutes"], j["move"]), ("for colab", None, 60, False))
        self.assertGreater(j["units"], 0)

    def test_a_lost_machine_gives_its_jobs_back_a_few_times(self):
        real, k.close_machines = k.close_machines, lambda only=None: [only]
        try:
            for n in range(4):
                self.store.set(self.job, state="on colab", machine="pool-test")
                self.machine.give_back(self.store)
                self.assertEqual(self.store.get(self.job)["state"], "for colab" if n < 3 else "failed")
        finally:
            k.close_machines = real


if __name__ == "__main__":
    unittest.main()
