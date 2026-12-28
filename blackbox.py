"""What the PC looked like in its last minutes. A crashed PC cannot tell it afterwards, so the guard writes one line every few seconds and
makes Windows put it on the disk at once. After a crash the last lines, the jobs that ran and Windows' own reason become one report."""

import json
import os
import re
import subprocess
import time

from store import STATE

FOLDER, CRASHES, DAYS = STATE / "blackbox", STATE / "crashes", 30
COLUMNS = "time,ram_free,commit_free,locked,pages_in,nonpaged_pool,card_used,busy,hot,asleep,level,running,biggest"
MEANING = {
    0x10E: "the graphics memory manager of Windows gave up",
    0x116: "the graphics driver did not answer any more",
    0x117: "the graphics driver did not answer in time",
    0x119: "the graphics scheduler found a fault",
    0x133: "a driver blocked the processor for too long",
    0x9F: "a driver did not manage a change between sleeping and waking",
    0x1A: "Windows found its memory tables damaged",
    0x154: "Windows lost its compressed memory or page file",
    0x7A: "a page could not be read back from the page file",
    0: "no reason was saved: power loss, a forced switch-off or a total standstill",
}


def meaning(code, first):
    if code == 0x10E and first == 0x2D:
        return "the graphics driver could not map card memory while Windows set the card up; so far this came with almost no free memory"
    return MEANING.get(code, "see 'bug check code' in Microsoft's documentation")


class BlackBox:
    def __init__(self):
        self.last = 0

    def write(self, live, level, running, biggest, now=None):
        """One line every ten seconds, and with every look when memory is short."""
        now = now or time.time()
        if now - self.last < 10 and not level:
            return
        FOLDER.mkdir(parents=True, exist_ok=True)
        file = FOLDER / time.strftime("%Y-%m-%d.csv", time.localtime(now))
        new, self.last = not file.exists(), now
        jobs = " ".join(f"{j['id']}:{j['project']}:{j['name']}:{j['ram_now']:.0f}MB" + ("(held)" if j["frozen"] else "") for j in running)
        cells = [time.strftime("%H:%M:%S", time.localtime(now))]
        cells += [f"{live.get(k, 0):.0f}" for k in ("ram_free", "commit_free", "locked", "pages_in", "nonpaged_pool", "used", "busy", "hot")]
        cells += [str(int(bool(live.get("asleep")))), str(level), jobs.replace(",", " "), biggest.replace(",", " ")]
        with file.open("a", encoding="utf8") as f:
            f.write((COLUMNS + "\n" if new else "") + ",".join(cells) + "\n")
            f.flush()
            os.fsync(f.fileno())
        if new:
            for old in sorted(FOLDER.glob("????-??-??.csv"))[:-DAYS]:
                old.unlink()


def lines_before(moment, count=40):
    """The last lines that were written before this moment."""
    found = []
    for day in (moment - 86400, moment):
        file = FOLDER / time.strftime("%Y-%m-%d.csv", time.localtime(day))
        if file.exists():
            date = time.strftime("%Y-%m-%d ", time.localtime(day))
            rows = file.read_text("utf8", "replace").replace("\0", "").split("\n")[1:]
            found += [date + r for r in rows if re.match(r"\d\d:\d\d:\d\d,", r) and at(date + r) <= moment]
    return found[-count:]


def at(line):
    return time.mktime(time.strptime(line[:19], "%Y-%m-%d %H:%M:%S"))


def unclean_starts(days=30):
    """[(when Windows came back, stop code, first value)] of the last days, from Windows' own log."""
    ask = f"*[System[Provider[@Name='Microsoft-Windows-Kernel-Power'] and (EventID=41) and TimeCreated[timediff(@SystemTime) <= {days * 86400000}]]]"
    try:
        run = ["wevtutil", "qe", "System", f"/q:{ask}", "/f:xml", "/c:40", "/rd:true"]
        text = subprocess.run(run, capture_output=True, timeout=30, creationflags=subprocess.CREATE_NO_WINDOW).stdout.decode("utf8", "replace")
    except (OSError, subprocess.TimeoutExpired):
        return []
    found = []
    for event in re.findall(r"<Event .*?</Event>", text, re.S):
        when = re.search(r"SystemTime='([\d\-]+T[\d:]+)", event) or re.search(r'SystemTime="([\d\-]+T[\d:]+)', event)
        value = lambda name: int((re.search(rf"Name=['\"]{name}['\"]>([^<]+)<", event) or [0, "0"])[1], 0)
        if when:
            began = time.mktime(time.strptime(when[1], "%Y-%m-%dT%H:%M:%S")) - time.timezone
            found.append((began, value("BugcheckCode"), value("BugcheckParameter1")))
    return found[::-1]


def report_new_crashes(store):
    """Writes a report for every crash that has none yet and gives them back."""
    CRASHES.mkdir(parents=True, exist_ok=True)
    fresh = []
    for began, code, first in unclean_starts():
        file = CRASHES / time.strftime("%Y%m%d_%H%M%S.json", time.localtime(began))
        if file.exists():
            continue
        rows = lines_before(began)
        rows = rows if rows and began - at(rows[-1]) < 6 * 3600 else []
        last = at(rows[-1]) if rows else began - 60
        there = store.db.execute(
            "select id, project, name, state, started, machine, about from jobs where asked < ? and coalesce(ended, 9e9) > ? order by id",
            (began, last),
        ).fetchall()
        jobs = [
            dict(id=r[0], project=r[1], name=r[2], state=r[3], ran_here=bool(r[4]) and not r[5], why=json.loads(r[6]).get("why", "")) for r in there
        ]
        report = dict(
            windows_came_back=time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(began)), stop_code=f"0x{code:X}", first_value=f"0x{first:X}"
        )
        report.update(meaning=meaning(code, first), last_look=rows[-1][:19] if rows else None, jobs=jobs, columns=COLUMNS, last_lines=rows)
        file.write_text(json.dumps(report, indent=1, ensure_ascii=False), "utf8")
        fresh.append(report)
    return fresh


def reports():
    return [json.loads(f.read_text("utf8")) for f in sorted(CRASHES.glob("*.json"))] if CRASHES.exists() else []
