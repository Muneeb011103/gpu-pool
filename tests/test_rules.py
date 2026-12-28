"""Every situation the owner asked about, without touching the real card. python -X utf8 tests/test_rules.py"""

import sys
from pathlib import Path

HOME = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HOME))


import copy, json, unittest
from pathlib import Path
import colab_worker as w
import rules as r

S = json.loads((HOME / "settings.json").read_text("utf8"))
S["colab"]["machines_at_once"] = 1
ALL = list(S["colab"]["cards"])
NOW = 100000.0
TWO = copy.deepcopy(S)
TWO["colab"]["machines_at_once"] = 2  # if Google ever gives two machines at once


def job(id, gb, **more):
    return {
        **dict(
            id=id,
            asked=NOW - 60,
            first=False,
            light=False,
            vram=int(gb * 1024),
            ram=1000,
            minutes=None,
            vram_now=0,
            ram_now=0,
            started=None,
        ),
        **more,
    }


def on(id, gb, using=None, **more):
    return job(id, gb, started=NOW - 600, vram_now=int((gb if using is None else using) * 1024), ram_now=1000, **more)


def live(jobs=(), outside=300, busy=30, **more):
    return {
        **dict(
            total=8188,
            used=outside + sum(j["vram_now"] for j in jobs),
            busy_minute=busy,
            hot=70,
            ram_free=8000,
            commit_free=20000,
        ),
        **more,
    }


class Here(unittest.TestCase):
    def test_memory_locked_by_drivers_stops_this_card_and_not_colab(self):
        bad = live(locked=7100)
        self.assertIn("restart the PC", r.fits(job(1, 1), [], bad, S))
        self.assertIn("restart the PC", r.fits(job(1, 1, light=True), [], bad, S))
        self.assertEqual(r.fits(job(1, 1), [], live(locked=250), S), "")
        why = r.fits(job(1, 1), [], bad, S)
        self.assertEqual(r.local_or_colab(job(1, 1, asked=NOW, minutes=5), why, [], ALL, 100, bad, S, NOW), "colab")
        self.assertEqual(r.local_or_colab(job(1, 1, asked=NOW, minutes=5), why, [], ALL, 0, bad, S, NOW), "wait")

    def test_a_sleeping_card_is_not_woken_without_memory(self):
        self.assertIn("asleep", r.fits(job(1, 1, ram=100), [], live(asleep=True, ram_free=1200), S))
        self.assertEqual(r.fits(job(1, 1, ram=100), [], live(asleep=True, ram_free=4000), S), "")
        self.assertEqual(r.fits(job(1, 1, ram=100), [], live(asleep=False, ram_free=1200), S), "")

    def test_three_renders_at_once_wait_in_line(self):
        a, b, c = on(1, 3), job(2, 3), job(3, 3)
        now = live([a], busy=95)
        self.assertIn("busy", r.why_not_now(b, [b, c], [a], now, S, NOW))
        self.assertIn("busy", r.why_not_now(c, [b, c], [a], now, S, NOW))
        self.assertEqual(r.why_not_now(b, [b, c], [], live(), S, NOW), "")
        self.assertIn("first", r.why_not_now({**c, "asked": NOW}, [b, c], [], live(), S, NOW))

    def test_empty_card_starts_at_once(self):
        self.assertEqual(r.why_not_now(job(1, 6), [job(1, 6)], [], live(), S, NOW), "")

    def test_6_gb_runs_and_3_gb_is_held(self):
        a = on(1, 6)
        self.assertIn("needs 3.0 GB", r.fits(job(2, 3), [a], live([a]), S))

    def test_4_gb_runs_and_2_gb_goes_through(self):
        a = on(1, 4)
        self.assertEqual(r.fits(job(2, 2), [a], live([a]), S), "")

    def test_room_asked_for_is_kept_before_it_is_used(self):
        a = on(1, 6, using=0.2)
        self.assertIn("needs 3.0 GB", r.fits(job(2, 3), [a], live([a]), S))

    def test_two_full_renders_do_not_share_a_busy_card(self):
        a = on(1, 2)
        self.assertIn("94% busy", r.fits(job(2, 2), [a], live([a], busy=94), S))
        self.assertEqual(r.fits(job(2, 2, light=True), [a], live([a], busy=94), S), "")

    def test_busy_is_measured_before_a_second_render(self):
        a = on(1, 2)
        self.assertIn("measuring", r.fits(job(2, 2), [a], live([a], busy=None), S))

    def test_smaller_one_passes_a_big_one_that_has_no_room(self):
        a, big, small = on(1, 4), job(2, 6), job(3, 2)
        w = [big, small]
        self.assertIn("needs", r.why_not_now(big, w, [a], live([a]), S, NOW))
        self.assertEqual(r.why_not_now(small, w, [a], live([a]), S, NOW), "")

    def test_big_one_is_not_passed_for_ever(self):
        a, big, small = on(1, 4), job(2, 6, asked=NOW - 3600), job(3, 2)
        self.assertIn("waited long", r.why_not_now(small, [big, small], [a], live([a]), S, NOW))
        light = job(4, 1, light=True)
        self.assertEqual(r.why_not_now(light, [big, light], [a], live([a]), S, NOW), "")

    def test_first_come_first_served(self):
        one, two = job(1, 2, asked=NOW - 90), job(2, 2)
        self.assertEqual(r.why_not_now(two, [one, two], [], live(), S, NOW), "number 1 is first")
        two["first"] = True
        self.assertEqual(r.why_not_now(two, [one, two], [], live(), S, NOW), "")

    def test_no_start_without_memory(self):
        self.assertIn("of memory", r.fits(job(1, 2), [], live(ram_free=900), S))
        self.assertIn("promise", r.fits(job(1, 2), [], live(commit_free=2000), S))

    def test_two_starts_at_once_do_not_count_the_same_memory(self):
        a = job(1, 2, started=NOW, ram=3000, light=True)
        self.assertIn("of memory", r.fits(job(2, 1, ram=3000, light=True), [a], live(ram_free=6000), S))

    def test_other_projects_are_respected(self):
        self.assertEqual(r.fits(job(1, 2), [], live(outside=1500), S, True), "another project is rendering")
        self.assertEqual(r.fits(job(1, 2, light=True), [], live(outside=1500), S, True), "")
        self.assertIn("needs 5.0", r.fits(job(1, 5, light=True), [], live(outside=500), S, True))
        self.assertIn("needs 5.0", r.fits(job(1, 5), [], live(outside=4000), S))

    def test_hot_card_gets_no_extra_work(self):
        a = on(1, 2)
        self.assertIn("hot", r.fits(job(2, 1, light=True), [a], live([a], hot=90), S))
        self.assertEqual(r.fits(job(2, 1), [], live(hot=90), S), "")


class Colab(unittest.TestCase):
    C = S["colab"]

    def machine(self, card="G4", **more):
        return {**dict(name="m1", card=card, busy=20), **more}

    def test_small_job_gets_a_cheap_card(self):
        self.assertIn(r.card_to_rent(4096, 60, ALL, 198, self.C)[0], ("T4", "L4"))

    def test_16_gb_does_not_go_on_a_15_gb_card(self):
        self.assertEqual(r.card_to_rent(16 * 1024, 60, ALL, 198, self.C)[0], "L4")

    def test_two_16_gb_jobs_share_and_the_next_takes_the_free_place(self):
        go = lambda line, running, busy=20: w.may_start([{**j, "asked": NOW} for j in line], running, busy, 39 * 1024, S["busy_below"], NOW)
        a, b, c, d = on(1, 16), on(2, 16), job(3, 16), job(4, 7)
        self.assertEqual(go([b], [a]), 2)
        self.assertIsNone(go([c], [a, b]))
        self.assertEqual(go([c, d], [a, b]), 4)
        self.assertEqual(go([c], [b]), 3)

    def test_full_renders_take_turns_on_a_busy_rented_card(self):
        go = lambda line, running, busy: w.may_start([{**j, "asked": NOW} for j in line], running, busy, 15 * 1024, S["busy_below"], NOW)
        self.assertIsNone(go([job(2, 4)], [on(1, 4)], 97))
        self.assertIsNone(go([job(2, 4)], [on(1, 4)], None))
        self.assertEqual(go([job(2, 4)], [on(1, 4)], 30), 2)
        self.assertEqual(go([job(2, 4), job(3, 4, light=True)], [on(1, 4)], 97), 3)
        self.assertEqual(go([job(2, 4)], [], None), 2)
        self.assertEqual(r.fits_on(job(2, 4), self.machine("T4", busy=97), [on(1, 4)], S), "")  # its files may already travel

    def test_a_big_job_on_the_machine_is_not_passed_for_ever(self):
        line = [{**job(2, 12), "asked": NOW - 1300}, {**job(3, 2, light=True), "asked": NOW}]
        self.assertIsNone(w.may_start(line, [on(1, 6)], 90, 15 * 1024, 60, NOW))
        line[0]["asked"] = NOW - 100
        self.assertEqual(w.may_start(line, [on(1, 6)], 90, 15 * 1024, 60, NOW), 3)

    def test_the_line_of_a_machine_has_an_end(self):
        self.assertEqual(r.fits_on(job(9, 1), self.machine(), [on(n, 1) for n in range(self.C["jobs_on_one_machine"])], S), "its line is full")

    def test_no_job_goes_to_a_machine_that_is_still_starting(self):
        self.assertEqual(r.fits_on(job(2, 1), self.machine(opening=True), [], S), "it is still starting")

    def test_a_job_too_big_for_the_open_machine_gets_its_turn(self):
        m, big = self.machine("T4"), job(2, 30, asked=NOW - 60)
        self.assertFalse(r.drains(m, [big], [m], S, NOW))
        big["asked"] = NOW - 1900
        self.assertTrue(r.drains(m, [big], [m], S, NOW))
        self.assertFalse(r.drains(m, [job(3, 4, asked=NOW - 9000)], [m], S, NOW))
        self.assertIn("another card follows", r.fits_on(job(4, 1), {**m, "draining": True}, [], S))

    # --- collect first, then rent
    def rent(self, line, allowed=ALL, units=190):
        name, batch, why = r.what_to_rent(line, allowed, units, S, NOW)
        return name, [j["id"] for j in batch], why

    def small(self, id, gb, **more):
        return job(id, gb, **{**dict(minutes=2, light=True, asked=NOW - 30), **more})

    def test_one_small_job_does_not_rent_a_machine_at_once(self):
        name, ids, why = self.rent([self.small(1, 5)])
        self.assertIsNone(name)
        self.assertEqual(ids, [1])
        self.assertIn("5.0 of", why)

    def test_five_gb_never_gets_a_big_card(self):
        name, _, why = self.rent([self.small(1, 5, asked=NOW - 700)])
        self.assertIn(name, ("T4", "L4"))
        self.assertIn("waited", why)

    def test_enough_jobs_to_fill_a_card_rent_it_at_once(self):
        line = [self.small(n, 5) for n in (1, 2, 3)]
        self.assertIsNone(self.rent(line[:1], ["T4"])[0])
        name, ids, why = self.rent(line, ["T4"])
        self.assertEqual((name, ids), ("T4", [1, 2, 3]))
        self.assertIn("100%", why)

    def test_the_owners_example_26_of_32_gb(self):
        s = copy.deepcopy(S)
        s["colab"]["cards"] = {"X32": dict(vram=32, speed=1, units=3)}
        rent = lambda *gb: r.what_to_rent([self.small(n, g) for n, g in enumerate(gb)], ["X32"], 190, s, NOW)[0]
        self.assertIsNone(rent(5))
        self.assertIsNone(rent(5, 6, 8))
        self.assertEqual(rent(5, 6, 8, 7), "X32")
        self.assertEqual(rent(14, 14), "X32")

    def test_long_work_does_not_wait_for_company(self):
        name, _, why = self.rent([job(1, 3, minutes=60)])
        self.assertIsNotNone(name)
        self.assertIn("keep it busy", why)

    def test_first_goes_at_once(self):
        self.assertIsNotNone(self.rent([self.small(1, 3, first=True)])[0])

    def test_the_units_kept_back_are_never_spent(self):
        name, _, why = self.rent([job(1, 3, minutes=600)], units=10.2)
        self.assertIsNone(name)
        self.assertIn("more units", why)

    def test_many_jobs_together_are_cheaper_than_each_alone(self):
        line = [self.small(n, 3) for n in range(4)]
        together = r.paid_minutes(line, "T4", self.C)[0]
        alone = sum(r.paid_minutes([j], "T4", self.C)[0] for j in line)
        self.assertLess(together, 0.5 * alone)

    def test_128_gb_is_refused_at_once_with_the_reason(self):
        name, why, _ = r.card_to_rent(128 * 1024, 60, ALL, 198, self.C)
        self.assertIsNone(name)
        self.assertIn("largest has 94 GB", why)

    def test_units_are_kept_back(self):
        self.assertIsNone(r.card_to_rent(4096, 60, ALL, 10.5, self.C)[0])
        self.assertIsNone(r.card_to_rent(4096, 6000, ALL, 198, self.C)[0])

    def test_one_machine_at_a_time(self):
        self.assertFalse(r.rent_or_wait(job(2, 80), [self.machine("T4")], {"m1": [on(1, 8, minutes=60)]}, S, NOW))

    def test_big_job_gets_a_second_machine_when_google_allows_two(self):
        m = self.machine("T4")
        self.assertTrue(r.rent_or_wait(job(2, 80), [m], {"m1": [on(1, 8, minutes=60)]}, TWO, NOW))

    def test_no_third_machine(self):
        ms = [self.machine("T4"), self.machine("L4", name="m2")]
        self.assertFalse(r.rent_or_wait(job(3, 80), ms, {"m1": [on(1, 8)], "m2": [on(2, 8)]}, TWO, NOW))

    def test_a_machine_that_is_free_soon_is_waited_for(self):
        m = self.machine("L4")
        self.assertFalse(r.rent_or_wait(job(2, 20), [m], {"m1": [on(1, 20, minutes=20)]}, TWO, NOW))
        self.assertTrue(r.rent_or_wait(job(2, 20), [m], {"m1": [on(1, 20, minutes=200)]}, TWO, NOW))

    def test_8_gb_job_alone_on_a_big_card(self):
        m, long = self.machine("G4"), on(1, 8, minutes=2000, can_resume=True)
        self.assertIn(r.smaller_card(m, [long], [], ALL, S, NOW), ("L4", "T4", None))
        a100, slow = self.machine("A100"), on(1, 8, minutes=300, can_resume=True)
        self.assertEqual(r.smaller_card(a100, [slow], [], ALL, S, NOW), "L4")
        self.assertIsNone(r.smaller_card(a100, [{**slow, "can_resume": False}], [], ALL, S, NOW))
        self.assertIsNone(r.smaller_card(a100, [slow], [job(2, 8)], ALL, S, NOW))
        self.assertIsNone(r.smaller_card(a100, [on(1, 8, minutes=20, can_resume=True)], [], ALL, S, NOW))

    def test_a_job_that_names_its_cards_gets_no_other(self):
        j = job(2, 4, minutes=60)
        j["cards"] = ["T4"]
        self.assertEqual(r.card_to_rent(4096, 60, r.cards_for(j, ALL), 198, self.C)[0], "T4")
        self.assertEqual(r.fits_on(j, self.machine("A100"), [], S), "not a card for this job")
        self.assertEqual(r.fits_on(j, self.machine("T4"), [], S), "")
        self.assertEqual(r.fits_on(job(3, 4), self.machine("A100"), [], S), "")
        self.assertTrue(r.rent_or_wait(j, [self.machine("L4")], {"m1": [on(1, 4, minutes=5)]}, TWO, NOW))

    def test_google_has_no_card(self):
        only = {**job(1, 4, asked=NOW - 60), "command": []}
        both = {**only, "command": ["x"]}
        self.assertEqual(r.after_refusal(only, 1, self.C, NOW)[0], "for colab")
        self.assertEqual(r.after_refusal({**only, "asked": NOW - 5 * 3600}, 9, self.C, NOW)[0], "failed")
        state, more = r.after_refusal(both, 1, self.C, NOW)
        self.assertEqual(state, "waiting")
        a = on(1, 6, minutes=300)
        again = {**job(2, 6, minutes=30, asked=NOW - 600), **more}
        self.assertEqual(r.local_or_colab(again, "x", [a], ALL, 198, live([a]), S, NOW), "wait")
        self.assertEqual(r.local_or_colab(again, "x", [a], ALL, 198, live([a]), S, NOW + 1000), "colab")
        self.assertEqual([r.ask_again(n) for n in (1, 2, 3, 9)], [3, 6, 12, 15])

    def test_local_queue_too_long_goes_to_colab(self):
        a, j = on(1, 6, minutes=300), job(2, 6, minutes=30, asked=NOW - 600)
        self.assertEqual(r.local_or_colab(j, "x", [a], ALL, 198, live([a]), S, NOW), "colab")
        short = on(1, 6, minutes=12)
        self.assertEqual(r.local_or_colab(j, "x", [short], ALL, 198, live([short]), S, NOW), "wait")
        self.assertEqual(r.local_or_colab(job(3, 20), "x", [], ALL, 198, live(), S, NOW), "colab")
        self.assertEqual(r.local_or_colab(j, "x", [a], ALL, 5, live([a]), S, NOW), "wait")


class Mature(unittest.TestCase):
    """What was added after three crashes of the PC in one day."""

    def test_work_for_the_processor_needs_no_card(self):
        cpu = job(1, 0, ram=1000, cores=4)
        for bad in (dict(locked=7100), dict(asleep=True, ram_free=2100), dict(hot=95)):
            self.assertEqual(r.fits(cpu, [on(2, 6)] if "hot" in bad else [], live(busy=99, **bad), S, True), "")
        self.assertIn("processor", r.fits(cpu, [on(2, 0, cores=12)], live(cores=16), S))

    def test_processor_and_card_do_not_wait_for_each_other(self):
        render, cpu = job(1, 3), job(2, 0, cores=2)
        self.assertEqual(r.why_not_now(cpu, [render, cpu], [], live(), S, NOW), "")

    def test_card_memory_is_promised_a_second_time_until_the_real_number_is_known(self):
        self.assertIn("promise", r.fits(job(1, 6, ram=1000), [], live(commit_free=9000), S))
        self.assertEqual(r.fits(job(1, 6, ram=1000), [], live(commit_free=9000, commit_room=8000), S), "")
        self.assertEqual(r.promise(job(1, 1, ram=900, commit=1724)), 1924)
        self.assertEqual(r.promise(job(1, 1, ram=900, commit=2500)), 2500)

    def test_a_job_that_grew_keeps_its_bigger_place(self):
        a = on(1, 2, using=4)
        self.assertIn("on the card", r.fits(job(2, 4, light=True), [a], live([a]), S))

    def test_the_unused_part_of_a_place_is_lent_only_to_jobs_that_lose_nothing(self):
        a = on(1, 6, using=1, peak=1100, peak_ram=1000)
        self.assertIn("on the card", r.fits(job(2, 3), [a], live([a]), S, now=NOW))
        self.assertEqual(r.fits(job(2, 3, light=True), [a], live([a]), S, now=NOW), "")
        self.assertEqual(r.fits(job(2, 3, can_resume=True), [a], live([a]), S, now=NOW), "")
        young = {**a, "started": NOW - 60}
        self.assertIn("on the card", r.fits(job(2, 3, light=True), [young], live([a]), S, now=NOW))

    def test_nothing_starts_while_a_job_is_held_still(self):
        a = on(1, 1, frozen=dict(at=NOW, ram=2000, times=1))
        self.assertIn("held still", r.fits(job(2, 0), [a], live([a]), S))

    def test_after_a_crash_heavy_work_waits_until_windows_has_settled(self):
        came_back = NOW - 1800
        left, wake = r.after_a_crash(NOW, NOW - 120, came_back, S)
        self.assertEqual((left, wake), (S["settle_after_crash"] - 2, 2 * S["wake_free"]))
        self.assertIn("back from a crash", r.fits(job(1, 3), [], live(settling=left), S))
        self.assertIn("back from a crash", r.fits(job(1, 0), [], live(settling=left), S))
        self.assertEqual(r.fits(job(1, 1, light=True), [], live(settling=left), S), "")
        self.assertEqual(r.after_a_crash(NOW, NOW - 3600, came_back - 1900, S)[0], 0)  # it has settled
        self.assertEqual(r.after_a_crash(NOW, NOW - 60, NOW - 2 * 86400, S), (0, S["wake_free"]))  # long ago
        self.assertEqual(r.after_a_crash(NOW, NOW - 60, None, S), (0, S["wake_free"]))

    def test_for_a_day_after_a_crash_the_card_is_woken_with_more_care(self):
        tight = live(asleep=True, ram_free=S["wake_free"] + 700)
        small = job(1, 1, ram=100)
        self.assertEqual(r.fits(small, [], tight, S), "")
        self.assertIn("not woken", r.fits(small, [], {**tight, "wake_free": 2 * S["wake_free"]}, S))

    def test_idle_programs_are_asked_for_memory_before_the_pc_runs_dry(self):
        self.assertIsNone(r.room_wanted(live(), [], S))
        self.assertEqual(r.room_wanted(live(ram_free=900), [], S), 30)  # nobody waits and no job runs: the third crash
        self.assertEqual(r.room_wanted(live(ram_free=500), [], S), 10)
        self.assertEqual(r.room_wanted(live(), [dict(why="needs 1.5 GB of memory, 0.0 GB can be given")], S), 30)
        self.assertIsNone(r.room_wanted(live(ram_free=500), [], {**S, "make_room": False}))

    def test_a_full_drive_stops_a_start(self):
        self.assertIn("drive", r.fits(job(1, 1), [], live(disk_free=900), S))

    def test_projects_take_turns(self):
        a, b, c = job(1, 2, project="A", asked=NOW - 900), job(2, 2, project="A", asked=NOW - 800), job(3, 2, project="B", asked=NOW - 60)
        self.assertEqual([j["id"] for j in r.in_order([a, b, c], {"A": 12}, NOW)], [3, 1, 2])
        self.assertEqual([j["id"] for j in r.in_order([a, b, c], {}, NOW)], [1, 2, 3])
        late = {**a, "asked": NOW - 3600}
        self.assertEqual(r.in_order([late, b, c], {"A": 50}, NOW)[0]["id"], 1)

    def test_a_job_bigger_than_the_memory_never_fits(self):
        self.assertFalse(r.can_ever_run_here(job(1, 1, ram=14000), live(ram=16087), S))

    def test_waiting_long_for_memory_goes_to_colab(self):
        j = job(1, 3, minutes=20, asked=NOW - 40 * 60)
        self.assertEqual(r.local_or_colab(j, "needs 1.5 GB of memory", [], ALL, 100, live(), S, NOW), "colab")
        self.assertEqual(r.local_or_colab({**j, "asked": NOW - 180}, "needs 1.5 GB of memory", [], ALL, 100, live(), S, NOW), "wait")

    def test_one_day_never_uses_more_than_its_share(self):
        c = S["colab"]
        self.assertEqual(r.may_spend(190, 0, c), 35)
        self.assertEqual(r.may_spend(190, 25, c), 10)
        self.assertEqual(r.may_spend(12, 0, c), 12)
        self.assertIsNone(r.card_to_rent(1000, 20, ALL, r.may_spend(190, 25, c), c)[0])

    def test_silence_costs_little_on_every_card(self):
        for name, card in S["colab"]["cards"].items():
            units = r.silence_allowed(name, S["colab"]) / 3600 * card["units"]
            self.assertLessEqual(units, 0.9)
        self.assertGreater(r.silence_allowed("T4", S["colab"]), 28 * 60)

    def test_progress_that_was_measured_counts_more_than_a_guess(self):
        c = S["colab"]
        a = dict(started=NOW - 600, minutes=100, progress=0.5)
        self.assertAlmostEqual(r.left(a, c["cards"]["T4"], c, NOW), 10)

    def test_a_long_line_gets_a_second_machine_when_google_gives_one(self):
        m, there = dict(name="m", card="T4"), [on(n, 3, minutes=30) for n in (1, 2)]
        new = job(3, 3, minutes=30)
        self.assertIn("second machine", r.fits_on(new, m, there, S, True, NOW))
        self.assertEqual(r.fits_on(new, m, there, S, False, NOW), "")
        self.assertEqual(r.fits_on({**new, "light": True}, m, there, S, True, NOW), "")

    # moving work to another card
    def move(self, jobs, waiting=(), card="T4", refused=(), units=100):
        return r.better_card(dict(name="m", card=card), jobs, list(waiting), ALL, units, S, NOW, refused)

    def test_a_growing_line_moves_to_a_faster_card(self):
        a = on(1, 6, minutes=60, can_resume=True, progress=0.1)
        found = self.move([a], [job(n, 6, minutes=60) for n in (2, 3, 4)])
        self.assertEqual(found[:2], ("L4", "now"))
        self.assertGreater(found[2], 1)

    def test_a_job_that_cannot_resume_is_never_stopped_for_a_move(self):
        a = on(1, 6, minutes=60, progress=0.5)
        found = self.move([a], [job(n, 6, minutes=60) for n in (2, 3, 4)])
        self.assertEqual(found[:2], ("L4", "when empty"))
        self.assertIsNone(self.move([a]))

    def test_a_job_that_is_nearly_ready_is_not_moved(self):
        a = on(1, 6, minutes=60, can_resume=True, progress=0.9)
        self.assertIsNone(self.move([a]))

    def test_a_card_google_has_just_refused_is_not_waited_for(self):
        a = on(1, 6, minutes=60, can_resume=True, progress=0.1)
        found = self.move([a], [job(n, 6, minutes=60) for n in (2, 3, 4)], refused=("L4", "G4", "A100"))
        self.assertIsNone(found)

    def test_a_short_rest_is_not_worth_a_move(self):
        self.assertIsNone(self.move([{**on(1, 6, minutes=6, can_resume=True, progress=0.3), "started": NOW - 100}], [job(2, 6, minutes=3)]))

    def test_a_move_never_costs_the_reserve(self):
        a = on(1, 6, minutes=60, can_resume=True, progress=0.1)
        self.assertIsNone(self.move([a], [job(n, 6, minutes=60) for n in (2, 3, 4)], units=10.5))


class Worker(unittest.TestCase):
    def test_progress_is_read_from_what_a_program_says(self):
        for text, done in (
            ("a 10%\nb 56 %\n", 0.56),
            ("Frame 30/120 saved", 0.25),
            ("Shot 3 of 4", 0.75),
            ("nothing", None),
            ("12/28 16:00", None),
            ("300%", None),
        ):
            self.assertEqual(w.progress_in(text), done, text)

    def test_only_finished_new_files_go_home(self):
        import os, tempfile, time

        with tempfile.TemporaryDirectory() as t:
            for name, age in (("a", 100), ("b", 50), ("c", 2)):
                (Path(t) / name).write_text(name)
                os.utime(Path(t) / name, (time.time() - age,) * 2)
            names = lambda saved, ended: [os.path.basename(f[0]) for f in w.new_files(t, saved, time.time(), ended)]
            self.assertEqual(names({}, False), ["a", "b"])
            first = {p: [size, at] for p, size, at in w.new_files(t, {}, time.time(), False)}
            self.assertEqual(names(first, True), ["c"])
            (Path(t) / "a").write_text("changed")
            self.assertEqual(names(first, True), ["a", "c"])


if __name__ == "__main__":
    unittest.main(verbosity=1)
