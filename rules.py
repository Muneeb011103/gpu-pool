"""Who may start now, and what to rent on Colab. Only decisions: nothing here touches the computer, so every case can be tested.

A job is a dict: id, project, asked (time), first, light, vram, ram, commit, cores (what it needs, MB), minutes (its guess or None), vram_now,
ram_now, commit_now (measured while it runs), started, can_resume. A job with vram 0 works on the processor only."""


def needs_card(job):
    return job["vram"] > 0


def promise(job):
    """Memory that Windows must promise a job (its commit). Card memory is promised a second time in the PC's memory, so a job on the card
    needs both together until earlier runs have shown the real number."""
    return max(job.get("commit") or 0, job["ram"] + job["vram"])


def kept_place(job, newcomer, s, now):
    """(card, memory) kept for a running job. What it asked for stays its own even before it uses it, and when it has grown beyond that, so
    has its place. After some minutes the unused part may be lent, but only to light jobs and to jobs that can go on after a stop."""
    card, memory = max(job["vram"], job["vram_now"]), max(job["ram"], job["ram_now"])
    lent = newcomer and (newcomer["light"] or newcomer.get("can_resume"))
    if lent and now and job.get("started") and now - job["started"] > s.get("settled_after", 5) * 60 and job.get("peak_ram"):
        card = min(card, max(job["vram_now"], job.get("peak") or 0) * 1.25 + 200)
        memory = min(memory, max(job["ram_now"], job["peak_ram"]) * 1.25 + 200)
    return card, memory


def free_for_new(running, live, s, outside_render=False, newcomer=None, now=0):
    """(card MB, real memory MB, promised memory MB) that a new job may take."""
    outside = max(0, live["used"] - sum(j["vram_now"] for j in running))
    if outside_render:
        outside = max(outside, s["outside_render_vram"])  # another project renders and may still grow
    places = [kept_place(j, newcomer, s, now) for j in running]
    card = live["total"] - outside - sum(p[0] for p in places) - s["vram_reserve"]
    coming = sum(max(0, p[1] - j["ram_now"]) for p, j in zip(places, running))
    promised = sum(max(0, promise(j) - (j.get("commit_now") or j["ram_now"])) for j in running)
    return card, live["ram_free"] - coming - s["ram_reserve"], live["commit_free"] + live.get("commit_room", 0) - promised - s["commit_reserve"]


def fits(job, running, live, s, outside_render=False, now=0):
    """ "" when this job could start now, else the reason in plain words. The order in the queue is not looked at here."""
    card, ram, commit = free_for_new(running, live, s, outside_render, job, now)
    if live.get("settling", 0) > 0 and not job["light"]:
        return f"the PC has just come back from a crash; heavy work starts again in {live['settling']:.0f} min, when Windows has settled"
    if needs_card(job):
        if live.get("locked", 0) >= s["locked_limit"]:
            held = f"drivers hold {live['locked'] / 1024:.1f} GB of the PC's memory locked, which came before every crash that was measured"
            return f"{held}; restart the PC (Restart, not Shut down), then it starts by itself or can be asked again"
        wake_free = live.get("wake_free") or s["wake_free"]
        if live.get("asleep") and live["ram_free"] < wake_free:
            wanted, there = wake_free / 1024, live["ram_free"] / 1024
            return f"the card is asleep and is not woken while less than {wanted:.1f} GB of the PC's memory is free; {there:.1f} GB is free now"
        heavy = [j for j in running if not j["light"] and needs_card(j)]
        if not job["light"]:
            if outside_render:
                return "another project is rendering"
            if heavy and live.get("busy_minute") is None:
                return "measuring how busy the card is"
            if heavy and live["busy_minute"] >= s["busy_below"]:
                return f"the card is {live['busy_minute']:.0f}% busy; a second render would only make both slower"
        if running and live["hot"] >= s["hottest"]:
            return f"the card is {live['hot']} degrees hot"
        if job["vram"] > card:
            return f"needs {job['vram'] / 1024:.1f} GB on the card, {max(0, card) / 1024:.1f} GB can be given"
    if any(j.get("frozen") for j in running):
        return "memory is short: a running job is held still until there is room again"
    if job["ram"] > ram:
        return f"needs {job['ram'] / 1024:.1f} GB of memory, {max(0, ram) / 1024:.1f} GB can be given"
    if promise(job) > commit:
        return "Windows has almost no memory left to promise (real memory and page file together)"
    if live.get("disk_free", 1e9) < s.get("disk_reserve", 0):
        return f"the drive it works on has only {live['disk_free'] / 1024:.1f} GB left"
    cores, there = job.get("cores") or 0, live.get("cores", 1000) - s.get("cores_reserve", 0)
    if cores and running and cores + sum(j.get("cores") or 0 for j in running) > there:
        return "the processor is fully given away"
    return ""


def can_ever_run_here(job, live, s):
    memory = live["ram"] - s["windows_needs"] if "ram" in live and "windows_needs" in s else 1e9
    return job["vram"] <= live["total"] - s["vram_reserve"] and job["ram"] <= memory


def in_order(waiting, used=None, now=0, patience=30):
    """--first goes first, then who has waited long, then the project whose renders had the card least in the last hour, then who came first."""
    used = used or {}
    share = lambda j: int(used.get(j.get("project"), 0) // 5)
    return sorted(waiting, key=lambda j: (not j["first"], not (now and now - j["asked"] > patience * 60), share(j), j["asked"], j["id"]))


def why_not_now(job, waiting, running, live, s, now, outside_render=False, used=None):
    """ "" = start. Smaller jobs may pass a big one that has no room yet, but not for ever: after `patience` minutes only light jobs may."""
    reason = fits(job, running, live, s, outside_render, now)
    if reason:
        return reason
    for other in in_order(waiting, used, now, s["patience"]):
        if other["id"] == job["id"]:
            return ""
        if needs_card(other) != needs_card(job) and not other["first"]:
            continue  # work for the processor and work for the card do not wait for each other; the memory was checked above
        if not fits(other, running, live, s, outside_render, now):
            return f"number {other['id']} is first"
        if not job["light"] and now - other["asked"] > s["patience"] * 60:
            return f"number {other['id']} has waited long; the card is kept for it"
    return ""


# ---------------------------------------------------------------- Google Colab


def colab_minutes(minutes, card, c, megabytes=0):
    return c["setup"] + megabytes / c["upload_mb_a_second"] / 60 + minutes / card["speed"]


def cards_for(job, allowed):  # a job may name the cards it can use; an A100 has no video encoder
    return [n for n in allowed if n in job["cards"]] if job.get("cards") else list(allowed)


def after_a_crash(now, signed_in, crashed_at, s):
    """(minutes until heavy work may start, MB that must be free before a sleeping card is woken). `crashed_at` is when Windows came back
    from its last crash, or None. The measured crashes came when the card was woken with almost no memory free, and right after a restart
    a dozen programs start by themselves and take theirs."""
    if not crashed_at or now - crashed_at > 86400:
        return 0, s["wake_free"]
    fresh = signed_in >= crashed_at - 60  # nobody has signed in anew since: this is still the first session after the crash
    left = s["settle_after_crash"] - (now - signed_in) / 60 if fresh else 0
    return max(0, left), s["wake_free"] * s["careful_factor"]


def room_wanted(live, waiting, s):
    """Seconds after which idle programs are asked for memory they do not use, or None. It helps a waiting job, and when memory is short it
    comes before anything worse: with none left, waking the card can stop the whole PC, whoever took the memory."""
    if not s["make_room"]:
        return None
    if live["ram_free"] < s["ram_short"]:
        return 10
    if live["ram_free"] < s["ram_low"] or any("GB of memory," in j["why"] or "is not woken" in j["why"] for j in waiting):
        return 30
    return None


def ask_again(times):
    """Minutes until Google is asked again after it had no free card `times` times in a row."""
    return min(15, 3 * 2 ** (times - 1))


def after_refusal(job, times, c, now):
    """What happens to a job when Google gives no machine: (state, what to remember). A refusal is nobody's fault, so it never uses up one of
    the job's tries."""
    until = now + ask_again(times) * 60
    if job.get("command"):
        return "waiting", dict(no_colab_until=until, why="Google had no free card; waits for this PC again")
    if now - job["asked"] > c["give_up_after"] * 60:
        return "failed", dict(why=f"Google had no free card for {c['give_up_after'] / 60:.0f} hours")
    return "for colab", dict(why="Google has no free card now; asks again every few minutes, or takes the next free place on an open machine")


def may_spend(units, spent_today, c):
    """Units that may be used now: what the account holds, but no more than one day's share."""
    return min(units, c["units_never_spent"] + max(0, c.get("most_units_a_day", 1e9) - spent_today))


def card_to_rent(need, minutes, allowed, units, c, megabytes=0):
    """(card, minutes, units) or (None, reason, 0). The cheapest whole job wins, not the cheapest hour; a faster card wins when it costs little
    more."""
    big = {n: k for n, k in c["cards"].items() if n in allowed and k["vram"] * 1024 >= need}
    if not big:
        largest = max((k["vram"] for n, k in c["cards"].items() if n in allowed), default=0)
        return None, f"no Colab card has {need / 1024:.0f} GB; the largest has {largest} GB. Split the job into parts", 0
    took = {n: colab_minutes(minutes, k, c, megabytes) for n, k in big.items()}
    limit = min(c["most_units_for_one_job"], units - c["units_never_spent"])
    offers = sorted((took[n] / 60 * k["units"], took[n], n) for n, k in big.items() if took[n] / 60 * k["units"] <= limit)
    if not offers:
        return None, f"it would cost more than the {max(0, limit):.1f} units that may be spent", 0
    best = offers[0]
    for o in offers[1:]:
        if o[0] <= 1.3 * offers[0][0] and o[1] <= 0.7 * best[1]:
            best = o
    return best[2], best[1], best[0]


def turns_ahead(jobs, card, c, now):
    """Minutes of full renders that already stand in line on a rented machine; renders take turns there."""
    return sum(left(j, card, c, now) or (j["minutes"] or 30) / card["speed"] for j in jobs if not j["light"])


def fits_on(job, machine, jobs, s, more_machines=False, now=0):
    """ "" when the job may be sent to this rented machine. Its files travel while other jobs still work there, so the paid card never waits
    for them; the machine itself starts it as soon as memory and computing power are free (`may_start` in colab_worker.py)."""
    c = s["colab"]
    if machine.get("closing"):
        return "it is closing"
    if machine.get("opening"):
        return "it is still starting"
    if machine.get("draining"):
        return "it only finishes its jobs; another card follows it"
    if not cards_for(job, [machine["card"]]):
        return "not a card for this job"
    card = c["cards"][machine["card"]]
    if job["vram"] > card["vram"] * 1024:
        return "no room"
    if len(jobs) >= c["jobs_on_one_machine"]:
        return "its line is full"
    if more_machines and not job["light"] and turns_ahead(jobs, card, c, now) > c.get("long_line", 1e9):
        return "its line is long; a second machine costs the same units and ends sooner"
    return ""


def drains(machine, waiting, machines, s, now):
    """True when this machine should take no new jobs: another job can never run on it, has waited long, and no second machine may be rented."""
    c = s["colab"]
    room, late = c["cards"][machine["card"]]["vram"] * 1024, lambda j: now - j["asked"] > s["patience"] * 60
    return len(machines) >= c["machines_at_once"] and any(late(j) and (j["vram"] > room or not cards_for(j, [machine["card"]])) for j in waiting)


def work_minutes(batch, card, c):
    """Minutes a card needs for these jobs: full renders take turns, light jobs run beside them as far as the memory reaches."""
    k, minutes = c["cards"][card], lambda j: j["minutes"] or 30
    light = [j for j in batch if j["light"]]
    turns = sum(minutes(j) for j in batch if not j["light"])
    beside = max([minutes(j) for j in light] + [sum(minutes(j) * j["vram"] for j in light) / (k["vram"] * 1024)]) if light else 0
    return max(turns, beside) / k["speed"]


def paid_minutes(batch, card, c):
    """(minutes the machine is paid for, minutes of these in which its card stands still). Only the first files are waited for."""
    still = c["setup"] + batch[0].get("megabytes", 0) / c["upload_mb_a_second"] / 60
    return still + work_minutes(batch, card, c), still


def what_to_rent(waiting, allowed, units, s, now, wish=None):
    """A machine is paid by the minute, full or empty. So jobs are collected until one is worth renting: (card, the jobs for it, why now) or
    (None, the jobs so far, what is still missing). Worth it means one of: they ask for `full_at` of the card's memory; there is so much work
    that starting the machine is at most `still_share` of the paid time (a render often needs all the computing power with little memory, and
    then waiting for more jobs would save nothing); the oldest has waited `gather` minutes; or somebody asked with --first. `wish` is the card
    for which the last machine was given up."""
    c, line, offers = s["colab"], in_order(waiting), []
    for name in cards_for(line[0], allowed):
        k = c["cards"].get(name)
        if not k or line[0]["vram"] > k["vram"] * 1024:
            continue
        batch = [j for j in line if name in cards_for(j, allowed) and j["vram"] <= k["vram"] * 1024][: c["jobs_on_one_machine"]]
        paid, still = paid_minutes(batch, name, c)
        cost = paid / 60 * k["units"]
        if cost <= units - c["units_never_spent"]:
            offers.append((cost / sum(j["minutes"] or 30 for j in batch), paid, name, batch, still))
    if not offers:
        return None, [], "it would cost more units than may be spent"
    offers.sort(key=lambda o: o[:2])
    best = offers[0]
    for o in offers[1:]:
        if o[0] <= 1.3 * offers[0][0] and o[1] <= 0.7 * best[1]:
            best = o  # much faster for little more
    best = next((o for o in offers if o[2] == wish), best)
    _, paid, name, batch, still = best
    room, asked, oldest = c["cards"][name]["vram"] * 1024, sum(j["vram"] for j in batch), max((now - j["asked"]) / 60 for j in batch)
    if wish == name:
        return name, batch, "the last machine was given up for this card"
    if asked >= c["full_at"] * room:
        return name, batch, f"{len(batch)} jobs fill {min(100, 100 * asked / room):.0f}% of its memory"
    if still <= c["still_share"] * paid:
        return name, batch, f"{paid - still:.0f} min of work keep it busy"
    if batch[0]["first"]:
        return name, batch, "asked to go first"
    if oldest >= c["gather"]:
        return name, batch, f"waited {oldest:.0f} min for more jobs"
    so_far = f"{asked / 1024:.1f} of {room / 1024:.0f} GB so far, starts in {c['gather'] - oldest:.0f} min at the latest"
    return None, batch, f"collects jobs until a {name} is worth renting: {so_far}"


def left(job, card, c, now):
    """Minutes a job still needs on its card: from its own measured progress when there is some, else from its guess; None when it gave none."""
    if not job["started"]:
        return None if not job["minutes"] else job["minutes"] / card["speed"]
    ran, done = (now - job["started"]) / 60, job.get("progress") or 0
    if done >= 0.05 and ran >= 1:
        return max(0.5, ran * (1 - done) / done)
    return None if not job["minutes"] else max(1.0, job["minutes"] / card["speed"] - ran)


def rent_or_wait(job, machines, jobs_on, s, now):
    """True = rent another machine for this job. A machine that is free soon is worth waiting for; a bigger one is rented beside the first,
    never instead of it."""
    c = s["colab"]
    if len(machines) >= c["machines_at_once"]:
        return False
    for m in machines:
        card, there = c["cards"][m["card"]], jobs_on[m["name"]]
        if m.get("closing") or m.get("draining") or card["vram"] * 1024 < job["vram"] or not cards_for(job, [m["card"]]):
            continue
        times = [left(j, card, c, now) for j in there]
        if there and all(t is not None for t in times) and sum(times) <= c["worth_waiting_for_a_machine"]:
            return False
    return True


def better_card(machine, jobs, waiting, allowed, units, s, now, refused=()):
    """Should the work of this machine move to another card? Colab cannot make a machine bigger or smaller, so moving means: bring the results
    home, close it, rent the other one. Counted is everything that is still to do, here and there, with the minutes and units the move costs.

    (card, "now" or "when empty", units saved, minutes saved) or None. "now" stops the running jobs, so all of them must be able to go on where
    they stopped, and none may be nearly ready. "when empty" stops nobody: the machine takes no new jobs, and the waiting ones get the other card."""
    c = s["colab"]
    here, rests = c["cards"][machine["card"]], [left(j, c["cards"][machine["card"]], c, now) for j in jobs]
    if not jobs or any(r is None for r in rests) or any(machine.get(k) for k in ("closing", "opening", "draining")):
        return None
    running = [{**j, "minutes": max(0.1, r * here["speed"])} for j, r in zip(jobs, rests)]
    fits_card = lambda j, name: j["vram"] <= c["cards"][name]["vram"] * 1024 and bool(cards_for(j, [name]))
    mine = [j for j in waiting if fits_card(j, machine["card"])]
    stay = work_minutes(running + mine, machine["card"], c)
    stay_units, home = stay / 60 * here["units"], 2.0  # two minutes to fetch what is there
    movable = all(j.get("can_resume") and (j.get("progress") or 0) < 0.85 for j in jobs)
    offers = []
    for name, other in c["cards"].items():
        if name == machine["card"] or name in refused or name not in allowed:
            continue
        send = lambda batch: c["setup"] + sum(j.get("megabytes", 0) for j in batch) / c["upload_mb_a_second"] / 60
        ways = []
        if movable and all(fits_card(j, name) for j in running + mine):
            ways.append(("now", home, send(running + mine) + work_minutes(running + mine, name, c)))
        if mine and all(fits_card(j, name) for j in mine):
            ways.append(("when empty", work_minutes(running, machine["card"], c), send(mine) + work_minutes(mine, name, c)))
        for how, before, after in ways:
            cost, time = before / 60 * here["units"] + after / 60 * other["units"], before + after
            cheaper = stay_units - cost >= (1 if how == "now" else 0.5) and cost <= 0.75 * stay_units
            sooner = stay - time >= 10 and time <= 0.6 * stay and cost <= 1.3 * stay_units
            if (cheaper or sooner) and cost <= units - c["units_never_spent"]:
                offers.append((cost, time, name, how))
    if not offers:
        return None
    cost, time, name, how = min(offers)
    return name, how, round(stay_units - cost, 2), round(stay - time)


def smaller_card(machine, jobs, waiting, allowed, s, now):
    """The queue is empty and one job sits on a card that is too big: name of the cheaper card when moving really saves units, else None."""
    if waiting or len(jobs) != 1:
        return None
    found = better_card(machine, jobs, waiting, allowed, 1e9, s, now)
    return found[0] if found and s["colab"]["cards"][found[0]]["units"] < s["colab"]["cards"][machine["card"]]["units"] else None


def silence_allowed(card, c):
    """Seconds a rented machine goes on working when this PC says nothing (crash, no internet, closed lid). It may cost `silence_units` at
    most: long enough to restart the PC and take the machine over again, short enough that a night without anybody costs almost nothing."""
    return round(min(3600, max(c["silence_seconds"], c.get("silence_units", 0) / c["cards"][card]["units"] * 3600)))


def local_or_colab(job, blocked, running, allowed, units, live, s, now, megabytes=0):
    """For a job that can run in both places and is not allowed to start here now: "colab" when that ends clearly sooner, else "wait"."""
    c = s["colab"]
    if not c["enabled"] or not allowed or now < job.get("no_colab_until", 0):
        return "wait"
    minutes = job["minutes"] or 30
    name, there, _ = card_to_rent(job["vram"], minutes, cards_for(job, allowed), units, c, megabytes)
    if not name:
        return "wait"
    if not can_ever_run_here(job, live, s):
        return "colab"
    if blocked.startswith("drivers hold"):
        return "colab"  # waiting does not help here, only a restart
    waited = (now - job["asked"]) / 60
    if waited < 2:
        return "wait"
    rests = [max(1, (j["minutes"] or 60) - (now - j["started"]) / 60) for j in running if j["started"] and needs_card(j)]
    if rests:
        here = max(rests)
    else:  # nobody knows when other programs give the card or memory back; what has lasted an hour will last
        here = max(waited, 60 if blocked == "another project is rendering" else 5)
    return "colab" if there * 1.3 < here + minutes and here + minutes - there >= 10 else "wait"
