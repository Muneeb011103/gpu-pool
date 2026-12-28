"""What happens when memory runs out, without a single byte of real memory.   python -X utf8 tests/test_pressure.py"""

import sys
from pathlib import Path

HOME = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HOME))


import json
import unittest
from pathlib import Path

import agent_gate
import guard
import pressure as p

S = json.loads((HOME / "settings.json").read_text("utf8"))
NOW = 100000.0


def job(id, ram=1000, using=None, minutes_ago=10, **more):
    blank = dict(
        id=id,
        ram=ram,
        vram=1500,
        commit=0,
        ram_now=ram if using is None else using,
        vram_now=1200,
        shared_now=100,
        commit_now=2000,
        started=NOW - minutes_ago * 60,
    )
    return {
        **blank,
        **dict(frozen=None, order="", can_resume=False, colab=None, once=False, progress=None, tries=0, peak=0, peak_ram=0, peak_commit=0),
        **more,
    }


def live(ram_free=5000, commit_free=20000, **more):
    return {**dict(ram_free=ram_free, commit_free=commit_free, commit_room=0, pages_in=0, total=8188, used=3000), **more}


def looks(running, now_live, count, memory=None, start=NOW, step=2):
    """The first order within `count` looks, and at which look it came."""
    memory = {} if memory is None else memory
    for n in range(count):
        order = p.next_order(running, now_live, S, start + n * step, memory)
        if order:
            memory["last"] = start + n * step
            return order, n + 1
    return None, count


class Pressure(unittest.TestCase):
    def test_levels(self):
        for given, wanted in (
            (live(), 0),
            (live(900), 1),
            (live(500), 2),
            (live(200), 3),
            (live(commit_free=3500), 1),
            (live(commit_free=2000), 2),
            (live(commit_free=1000), 3),
        ):
            self.assertEqual(p.level(given, S), wanted, given)
        self.assertEqual(p.level(live(commit_free=1000, commit_room=16000), S), 0)  # the page file can still grow
        self.assertEqual(p.level(live(900, pages_in=9000), S), 2)  # a PC that only reads its page file is short of memory

    def test_nobody_is_touched_while_there_is_room(self):
        self.assertIsNone(looks([job(1, using=4000), job(2)], live(), 50)[0])

    def test_one_short_moment_is_not_enough(self):
        memory = {}
        self.assertIsNone(p.next_order([job(1)], live(500), S, NOW, memory))
        self.assertIsNone(p.next_order([job(1)], live(5000), S, NOW + 2, memory))
        self.assertIsNone(p.next_order([job(1)], live(500), S, NOW + 4, memory))

    def test_who_has_grown_is_held_not_who_came_last(self):
        (id, what, why), at = looks([job(1, ram=2000, using=4000, minutes_ago=50), job(2, minutes_ago=1)], live(500), 5)
        self.assertEqual((id, what, at), (1, "hold", 2))
        self.assertIn("asked for 2.0 GB and uses 3.9", why)

    def test_when_nobody_has_grown_the_last_one_is_held(self):
        self.assertEqual(looks([job(1, minutes_ago=50), job(2, minutes_ago=1)], live(500), 5)[0][:2], (2, "hold"))

    def test_an_almost_dry_pc_holds_at_once(self):
        self.assertEqual(looks([job(1)], live(200), 1)[0][:2], (1, "hold"))

    def test_small_jobs_are_not_worth_holding(self):
        self.assertIsNone(looks([job(1, using=40, shared_now=0, commit_now=60)], live(200), 20)[0])

    def test_when_holding_is_not_enough_the_cheapest_loss_goes_back(self):
        held = dict(at=NOW, ram=2000, times=1)
        old, resumes = job(1, minutes_ago=60, frozen=held), job(2, minutes_ago=90, frozen=held, can_resume=True)
        (id, what, _), at = looks([old, resumes], live(200, 1000), 10, dict(last=NOW - 10))
        self.assertEqual((id, what), (2, "back"))
        self.assertGreaterEqual(at, 4)

    def test_a_held_job_goes_on_only_when_its_memory_fits_again(self):
        a, b = job(1, frozen=dict(at=NOW - 60, ram=3000, times=1), ram_now=20), job(2)
        self.assertIsNone(looks([a, b], live(3000), 30, dict(last=NOW - 60))[0])
        (id, what, _), at = looks([a, b], live(4200), 30, dict(last=NOW - 60))
        self.assertEqual((id, what, at), (1, "go on", 3))

    def test_a_job_is_not_held_for_ever(self):
        long_ago = dict(at=NOW - 16 * 60, ram=9000, times=1)
        self.assertEqual(looks([job(1, frozen=long_ago, can_resume=True), job(2)], live(3000), 5, dict(last=NOW - 900))[0][1], "back")
        self.assertEqual(looks([job(1, frozen=long_ago), job(2)], live(3000), 5, dict(last=NOW - 900))[0][1], "go on")

    def test_a_full_card(self):
        a, b = job(1, vram=1500, vram_now=3500, shared_now=700, minutes_ago=30), job(2, vram=4000, vram_now=4000, shared_now=700, minutes_ago=40)
        full = live(used=8100)
        self.assertEqual(looks([a, b], full, 20, dict(last=NOW - 60))[0][:2], (1, "hold"))
        self.assertEqual(looks([{**a, "started": NOW - 60}, b], full, 20, dict(last=NOW - 60))[0][:2], (1, "back"))
        alone = job(3, vram=7000, vram_now=7600, shared_now=2500, colab="x", can_resume=True)
        order = looks([alone], full, 20, dict(last=NOW - 60))[0]
        self.assertEqual(order[:2], (3, "back"))
        self.assertGreaterEqual(p.new_need(alone, 8188, order[2])["vram"], 8188)
        self.assertIsNone(looks([{**alone, "colab": None}], full, 20, dict(last=NOW - 60))[0])

    def test_one_order_at_a_time(self):
        self.assertIsNone(p.next_order([job(1, order="hold"), job(2)], live(200), S, NOW + 3, dict(last=NOW, dry=3, short=3)))

    def test_the_next_try_asks_for_what_was_seen(self):
        self.assertEqual(p.new_need(job(1, peak=3000, peak_ram=4000, peak_commit=5000), 8188, "x"), dict(vram=3300, ram=4400, commit=5500))


class AfterDeath(unittest.TestCase):
    def verdict(self, restarted, **more):
        blank = dict(state="running", stop=0, submitted=True, can_resume=True, crashes=0)
        return guard.after_death({**blank, **more}, restarted, S)[0]

    def test_all_cases(self):
        for wanted, restarted, more in (
            ("again", True, {}),
            ("again", True, dict(state="waiting")),
            ("again", True, dict(crashes=1)),
            ("failed", True, dict(crashes=2)),  # the job itself may be what brings the PC down
            ("lost", True, dict(submitted=False)),
            ("again", True, dict(submitted=False, state="on colab")),  # paid work
            ("stopped", True, dict(stop=1)),
            ("again", False, {}),
            ("lost", False, dict(revived=True)),
            ("lost", False, dict(submitted=False)),
        ):
            self.assertEqual(self.verdict(restarted, **more), wanted, (restarted, more))


class Gate(unittest.TestCase):
    def test_what_is_stopped_and_what_passes(self):
        for command in (
            "nvidia-smi",
            "cd x && nvidia-smi --query-gpu=memory.used",
            "blender -b scene.blend -a",
            '& "C:\\Program Files\\Blender Foundation\\Blender 5.0\\blender.exe" --background a.blend',
            "timeout 60 blender-5.0 -b x.blend",
            "A=1 B=2 blender.exe -b x",
        ):
            self.assertIsNotNone(agent_gate.verdict(command), command)
        for command in (
            "gpu-pool run --vram 4 -- blender -b scene.blend",
            "grep -rn nvidia-smi .",
            "echo 'do not call nvidia-smi'",
            "blender --version",
            "ls blender -b",
            "cat > notes.md <<'EOF'\nnvidia-smi\nblender -b x\nEOF",
            "nvidia-smi # gpu-pool: direct",
            "python render.py",
            "",
        ):
            self.assertIsNone(agent_gate.verdict(command), command)


if __name__ == "__main__":
    unittest.main()
