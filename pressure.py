"""What to do when memory runs out while jobs run. Only decisions, like rules.py; guard.py measures and runner.py acts.

A job says what it needs before it starts, but it can grow: a scene has more in it than expected, a program leaks, or the owner opens a browser.
The steps, from mild to hard: (1) nothing new starts; (2) one job is held still and its memory moves to the page file, so the others go on and
nothing is lost; (3) it goes on as soon as there is room; (4) only when Windows is about to run dry, or when holding did not help, a job goes
back into the queue with the need that was measured. A job that can resume then goes on where it stopped, here or on Colab."""

CALM, LOW, SHORT, DRY = range(4)


def level(live, s):
    """How short memory is now. Real memory and promised memory (with the room the page file still has) are both looked at: a PC can have 12 GB
    left to promise and be unusable because no real memory is free."""
    ram, promise = live["ram_free"], live["commit_free"] + live.get("commit_room", 0)
    if ram < s["ram_dry"] or promise < s["commit_dry"]:
        return DRY
    if ram < s["ram_short"] or promise < s["commit_short"] or (ram < s["ram_low"] and live.get("pages_in", 0) > s["slow_pages"]):
        return SHORT
    if ram < s["ram_low"] or promise < s["commit_low"]:
        return LOW
    return CALM


def grown(job):
    """MB by which a job is over what it asked for."""
    return max(0, job["ram_now"] - job["ram"])


def lost_by_stopping(job, now):
    """Minutes of work that would have to be done again."""
    ran = (now - job["started"]) / 60 if job["started"] else 0
    return ran * (0.1 if job["can_resume"] else 1)


def next_order(running, live, s, now, memory):
    """(job number, "hold" | "go on" | "back", why) or None. One order at a time: then the next look shows what it did.
    `memory` is what the guard remembers between two looks: how many looks in a row each level has lasted, and when the last order was given."""
    now_level = level(live, s)
    for name, true in (
        ("short", now_level >= SHORT),
        ("dry", now_level == DRY),
        ("calm", now_level == CALM),
        ("full", card_is_full(running, live, s)),
    ):
        memory[name] = memory.get(name, 0) + 1 if true else 0
    active, held = [j for j in running if not j["frozen"]], [j for j in running if j["frozen"]]
    since = now - memory.get("last", 0)
    if any(j["order"] for j in running) and since < 8:
        return None  # the last order is not carried out yet
    if memory["dry"] >= 1 or memory["short"] >= 2:
        big = [j for j in active if j["ram_now"] + j["shared_now"] >= s["worth_holding"]]
        if big and since >= 2:  # who has grown beyond his place first, then who came last
            job = max(big, key=lambda j: (grown(j) > 200, grown(j) if grown(j) > 200 else 0, j["started"] or 0))
            why = f"it asked for {job['ram'] / 1024:.1f} GB and uses {job['ram_now'] / 1024:.1f}" if grown(job) > 200 else "it came last"
            return job["id"], "hold", f"only {live['ram_free'] / 1024:.1f} GB of memory is free; {why}"
        if memory["dry"] >= 4 and since >= 8:
            promised = live["commit_free"] + live.get("commit_room", 0) < s["commit_dry"]
            takes = lambda j: max(j["ram_now"] + j["shared_now"], j["commit_now"] if promised else 0)
            helps = [j for j in running if takes(j) >= s["worth_holding"]]
            if helps:
                job = min(helps, key=lambda j: lost_by_stopping(j, now))
                return job["id"], "back", "the PC is about to run out of memory and holding jobs still was not enough"
    if memory["full"] >= 4 and since >= 10 and len([j for j in active if j["vram_now"] > 0]) >= 2:
        on_card = [j for j in active if j["vram_now"] > 0]
        job = max(on_card, key=lambda j: (j["vram_now"] - j["vram"], j["started"] or 0))
        return job["id"], "back" if lost_by_stopping(job, now) <= 5 else "hold", "the card is full and jobs push each other into the PC's memory"
    if memory["full"] >= 10 and len(active) == 1 and active[0]["colab"] and active[0]["can_resume"] and not held:
        return active[0]["id"], "back", "it needs more than this card has"
    if held and since >= 6:
        job = min(held, key=lambda j: j["frozen"]["at"])
        need, waited, others = job["frozen"]["ram"], now - job["frozen"]["at"], len(active) > 0
        if job["frozen"].get("card") and others and waited < s["longest_hold"] * 60:
            return None  # it waits for the card, not for memory
        if memory["calm"] >= 3 and live["ram_free"] >= s["ram_low"] + need:
            return job["id"], "go on", "there is room again"
        if memory["calm"] >= 10 and not others and live["ram_free"] >= s["ram_low"] + need / 2:
            return job["id"], "go on", "nobody else works now"
        if waited > s["longest_hold"] * 60:
            if job["can_resume"] or job["frozen"]["times"] >= 4:
                return job["id"], "back", f"it was held still for {waited / 60:.0f} minutes"
            if memory["calm"] >= 3:
                return job["id"], "go on", "it has waited long enough"
    return None


def card_is_full(running, live, s):
    """The card has no room and jobs have begun to use the PC's memory instead of it."""
    spilled = sum(j["shared_now"] for j in running)
    return not live.get("asleep") and live["total"] - live["used"] < s["card_full"] and spilled > s["card_spill"]


def new_need(job, live_total, why):
    """What a job that was sent back asks for the next time: what it was seen to use, with a tenth more."""
    more = lambda asked, peak: max(asked, round((peak or 0) * 1.1))
    need = dict(
        vram=more(job["vram"], job.get("peak")), ram=more(job["ram"], job.get("peak_ram")), commit=more(job["commit"], job.get("peak_commit"))
    )
    if why.startswith("it needs more than this card"):
        need["vram"] = max(need["vram"], live_total)
    return need
