"""What this computer has free right now: graphics card, memory, page file, and which programs use them.

Windows and the NVIDIA driver are asked directly. No helper program (nvidia-smi, PowerShell) is started: nvidia-smi wakes a sleeping
card, and some services keep a piece of memory for every program that was ever started."""

import ctypes
import os
import re
import shutil
import struct
import subprocess
import time
import winreg
from ctypes import wintypes as w

MB, GB = 2**20, 2**30
_kernel = ctypes.WinDLL("kernel32", use_last_error=True)
_nt, _pdh, _psapi = ctypes.WinDLL("ntdll"), ctypes.WinDLL("pdh"), ctypes.WinDLL("psapi")
_ANY = ctypes.c_void_p
for _name, _args, _back in (
    ("OpenProcess", [w.DWORD, w.BOOL, w.DWORD], w.HANDLE),
    ("CloseHandle", [w.HANDLE], w.BOOL),
    ("CreateMutexW", [_ANY, w.BOOL, w.LPCWSTR], w.HANDLE),
    ("WaitForSingleObject", [w.HANDLE, w.DWORD], w.DWORD),
    ("ReleaseMutex", [w.HANDLE], w.BOOL),
    ("CreateJobObjectW", [_ANY, w.LPCWSTR], w.HANDLE),
    ("OpenJobObjectW", [w.DWORD, w.BOOL, w.LPCWSTR], w.HANDLE),
    ("SetInformationJobObject", [w.HANDLE, ctypes.c_int, _ANY, w.DWORD], w.BOOL),
    ("AssignProcessToJobObject", [w.HANDLE, w.HANDLE], w.BOOL),
    ("QueryInformationJobObject", [w.HANDLE, ctypes.c_int, _ANY, w.DWORD, _ANY], w.BOOL),
    ("TerminateJobObject", [w.HANDLE, w.UINT], w.BOOL),
):
    getattr(_kernel, _name).argtypes, getattr(_kernel, _name).restype = _args, _back
for _name in ("NtResumeProcess", "NtSuspendProcess"):
    getattr(_nt, _name).argtypes = [w.HANDLE]
_psapi.EmptyWorkingSet.argtypes = [w.HANDLE]


class _CardMemory(ctypes.Structure):
    _fields_ = [("total", ctypes.c_ulonglong), ("free", ctypes.c_ulonglong), ("used", ctypes.c_ulonglong)]


class _CardRates(ctypes.Structure):
    _fields_ = [("busy", ctypes.c_uint), ("memory", ctypes.c_uint)]


class _State(ctypes.Structure):
    _fields_ = [("size", w.DWORD), ("load", w.DWORD)]
    _fields_ += [(n, ctypes.c_ulonglong) for n in ("ram", "ram_free", "commit", "commit_free", "own", "own_free", "more")]


class _Key(ctypes.Structure):
    _fields_ = [("a", w.DWORD), ("b", w.WORD), ("c", w.WORD), ("d", ctypes.c_ubyte * 8), ("number", w.ULONG)]


_POWER = _Key(0xA45C254E, 0xDF1C, 0x4EFD, (ctypes.c_ubyte * 8)(0x80, 0x20, 0x67, 0xD1, 0x46, 0xA8, 0x50, 0xE0), 32)  # DEVPKEY_Device_PowerData
_DISPLAYS = "{4d36e968-e325-11ce-bfc1-08002be10318}"


class Card:
    """The NVIDIA card. `read()` gives megabytes, percent and degrees, and never wakes a sleeping card.

    The card of a laptop sleeps about one second after its last use. Opening the driver's library, reading from it and closing it each
    wake it up, and waking it needs free memory: with almost none left, Windows can stop the whole PC (0x10E, first value 0x2D). So
    Windows is asked first whether the card is awake (0.1 ms, wakes nothing), and the library is opened only then."""

    def __init__(self):
        self.last, self.node = dict(busy=0, hot=0), self._find()

    @staticmethod
    def _find():
        try:
            c, size = ctypes.WinDLL("cfgmgr32"), w.ULONG()
            c.CM_Get_Device_ID_List_SizeW(ctypes.byref(size), _DISPLAYS, 0x300)
            names = ctypes.create_unicode_buffer(size.value)
            c.CM_Get_Device_ID_ListW(_DISPLAYS, names, size, 0x300)
            name, node = next(n for n in names[:].split("\0") if "VEN_10DE" in n), w.DWORD()
            return None if c.CM_Locate_DevNodeW(ctypes.byref(node), name, 0) else node
        except (OSError, StopIteration):
            return None

    def asleep(self):
        if self.node is None:
            return False  # then we cannot know it
        kind, data, size = w.ULONG(), ctypes.create_string_buffer(256), w.ULONG(256)
        ask = ctypes.WinDLL("cfgmgr32").CM_Get_DevNode_PropertyW
        wrong = ask(self.node, ctypes.byref(_POWER), ctypes.byref(kind), data, ctypes.byref(size), 0)
        return not wrong and struct.unpack_from("<I", data.raw, 4)[0] == 4  # 1 = awake (D0), 4 = asleep (D3)

    @staticmethod
    def size():
        """MB on the card, from Windows' registry."""
        for n in range(8):
            try:
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, rf"SYSTEM\CurrentControlSet\Control\Class\{_DISPLAYS}\{n:04d}") as key:
                    if "NVIDIA" in winreg.QueryValueEx(key, "DriverDesc")[0]:
                        return winreg.QueryValueEx(key, "HardwareInformation.qwMemorySize")[0] // MB
            except OSError:
                pass
        raise RuntimeError("Windows does not list an NVIDIA card")

    def _ask(self, name, *args):
        code = getattr(self.lib, name)(*args)
        if code:
            raise RuntimeError(f"the graphics driver answered {name} with error {code}")

    def read(self):
        if self.asleep():
            self.last["busy"], total = 0, self.size()
            return dict(total=total, used=0, free=total, asleep=True, **self.last)
        m, r, t, handle = _CardMemory(), _CardRates(), ctypes.c_uint(), ctypes.c_void_p()
        self.lib = ctypes.WinDLL("nvml.dll")
        self._ask("nvmlInit_v2")
        try:
            self._ask("nvmlDeviceGetHandleByIndex_v2", 0, ctypes.byref(handle))
            for n in range(6):  # when the PC is short of memory the driver sometimes answers "unknown error" once; a moment later it is well
                try:
                    self._ask("nvmlDeviceGetMemoryInfo", handle, ctypes.byref(m))
                    break
                except RuntimeError:
                    if n == 5:
                        raise
                    time.sleep(0.5 * (n + 1))
            try:
                self._ask("nvmlDeviceGetUtilizationRates", handle, ctypes.byref(r))
                self.last["busy"] = r.busy
                self._ask("nvmlDeviceGetTemperature", handle, 0, ctypes.byref(t))
                self.last["hot"] = t.value
            except RuntimeError:
                pass  # the last known value is good enough for these two
        finally:
            self.lib.nvmlShutdown()  # while it is still awake; closing it later would wake it once more
        return dict(total=m.total // MB, used=m.used // MB, free=m.free // MB, asleep=False, **self.last)


def ram():
    s = _State()
    s.size = ctypes.sizeof(s)
    _kernel.GlobalMemoryStatusEx(ctypes.byref(s))
    return dict(ram=s.ram // MB, ram_free=s.ram_free // MB, commit=s.commit // MB, commit_free=s.commit_free // MB)


def page_file_room():
    """MB by which the page file can still grow: Windows lets it grow up to its maximum, as far as its drive has room (8 GB stay free).
    A page file that Windows sizes itself counts as 0: its limit is not written anywhere."""
    room = 0
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Memory Management") as key:
            entries = winreg.QueryValueEx(key, "PagingFiles")[0]
        for entry in entries:
            path, _, most = entry.rsplit(" ", 2)
            if int(most) and not path.startswith("?"):
                free = shutil.disk_usage(os.path.splitdrive(path)[0] + "\\").free
                room += max(0, min(int(most) - os.stat(path).st_size // MB, free // MB - 8192))
    except (OSError, ValueError):
        pass
    return room


def kernel():
    """Windows' own tallies in MB: `locked` is memory that drivers hold fast (it must come back when a program ends; a program that does
    not give it back fills the PC until it crashes, and only a restart helps), the two pools, and `pages_in`, the pages read back from
    disk since the start of the PC (its growth shows a PC that is slowed down by missing memory)."""
    raw, got = ctypes.create_string_buffer(1024), ctypes.c_ulong()
    if _nt.NtQuerySystemInformation(2, raw, 1024, ctypes.byref(got)):
        return dict(locked=0.0, paged_pool=0.0, nonpaged_pool=0.0, pages_in=0)
    number = lambda at: struct.unpack_from("<I", raw.raw, at)[0]
    locked = struct.unpack_from("<Q", raw.raw, 344)[0] * 4096 / MB
    return dict(locked=locked, paged_pool=number(112) * 4096 / MB, nonpaged_pool=number(116) * 4096 / MB, pages_in=number(80))


def driver_locked():
    return kernel()["locked"]


def programs():
    """{pid: name, started, own (memory only it uses, MB), whole, asked (promised by Windows, MB), work (processor time), handles, parent}."""
    size, got = 4 * MB, w.ULONG()
    while True:
        buffer = ctypes.create_string_buffer(size)
        if _nt.NtQuerySystemInformation(5, buffer, size, ctypes.byref(got)) & 0xFFFFFFFF != 0xC0000004:
            break
        size = max(size * 2, got.value + MB)
    raw, base, at, found = buffer.raw, ctypes.addressof(buffer), 0, {}
    long = lambda offset: struct.unpack_from("<Q", raw, at + offset)[0]
    while True:
        step, length, text = struct.unpack_from("<I", raw, at)[0], struct.unpack_from("<H", raw, at + 56)[0], long(64)
        pid, parent, handles = struct.unpack_from("<QQI", raw, at + 80)
        name = raw[text - base : text - base + length].decode("utf-16-le", "replace") if text else "idle"
        found[pid] = dict(name=name, started=long(32), own=long(8) / MB, whole=long(144) / MB, asked=long(200) / MB)
        found[pid].update(work=long(40) + long(48), handles=handles, parent=parent)
        if not step:
            return found
        at += step


class CardUsers:
    """{pid: (MB on the card, MB of the PC's memory used by the card)} from Windows' counters; the NVIDIA driver does not tell it on Windows.
    A job whose second number grows has no room on the card any more: it gets slow and eats normal memory instead."""

    class _Item(ctypes.Structure):
        _fields_ = [("name", w.LPWSTR), ("status", w.DWORD), ("value", ctypes.c_longlong)]

    def __init__(self):
        self.query, self.counters = w.HANDLE(), []
        if _pdh.PdhOpenQueryW(None, None, ctypes.byref(self.query)):
            return
        for kind in ("Dedicated", "Shared"):
            counter = w.HANDLE()
            if not _pdh.PdhAddEnglishCounterW(self.query, rf"\GPU Process Memory(*)\{kind} Usage", None, ctypes.byref(counter)):
                self.counters.append(counter)

    def read(self):
        found = {}
        if len(self.counters) < 2 or _pdh.PdhCollectQueryData(self.query):
            return found
        for which, counter in enumerate(self.counters):
            size, count = w.DWORD(), w.DWORD()
            _pdh.PdhGetFormattedCounterArrayW(counter, 0x400, ctypes.byref(size), ctypes.byref(count), None)
            buffer = ctypes.create_string_buffer(size.value + 4096)
            size.value += 4096
            if _pdh.PdhGetFormattedCounterArrayW(counter, 0x400, ctypes.byref(size), ctypes.byref(count), buffer):
                continue
            for item in (self._Item * count.value).from_buffer(buffer):
                pid = re.match(r"pid_(\d+)_", item.name or "")
                if pid and item.value > 0:
                    found.setdefault(int(pid[1]), [0.0, 0.0])[which] += item.value / MB
        return found

    def close(self):
        if self.query:
            _pdh.PdhCloseQuery(self.query)


def awake_clock():
    """Seconds this PC has been awake. A laptop that slept for an hour must not count that hour as work."""
    now = ctypes.c_ulonglong()
    _kernel.QueryUnbiasedInterruptTime(ctypes.byref(now))
    return now.value / 1e7


def boot():
    """(number of this start of Windows, when it was)."""
    _kernel.GetTickCount64.restype = ctypes.c_ulonglong
    began = time.time() - _kernel.GetTickCount64() / 1000
    try:
        place = r"SYSTEM\CurrentControlSet\Control\Session Manager\Memory Management\PrefetchParameters"
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, place) as key:
            return winreg.QueryValueEx(key, "BootId")[0], began
    except OSError:
        return round(began / 60), began


def front_program():
    """The program whose window the owner is using."""
    pid = w.DWORD()
    ctypes.windll.user32.GetWindowThreadProcessId(ctypes.windll.user32.GetForegroundWindow(), ctypes.byref(pid))
    return pid.value


def give_back_unused(pid):
    """Asks Windows to move a program's memory to its compressed store or the page file; the program goes on and fetches back what it
    needs. False when it belongs to somebody else."""
    handle = _kernel.OpenProcess(0x0500, False, pid)  # set quota, query
    if not handle:
        return False
    done = bool(_psapi.EmptyWorkingSet(handle))
    _kernel.CloseHandle(handle)
    return done


def stay_awake(yes):
    """While jobs run, the PC must not fall asleep by itself (closing the lid still works)."""
    _kernel.SetThreadExecutionState(0x80000001 if yes else 0x80000000)


class Turn:
    """A lock that Windows gives back by itself when its holder dies. Take and release it in the same thread."""

    def __init__(self, name):
        self.handle, self.mine = _kernel.CreateMutexW(None, False, name), False

    def take(self, wait_ms=0):
        if not self.mine:
            self.mine = _kernel.WaitForSingleObject(self.handle, wait_ms) in (0, 0x80)
        return self.mine

    def release(self):
        if self.mine:
            _kernel.ReleaseMutex(self.handle)
            self.mine = False


class Cage:
    """Keeps every program of one job together: its memory can be counted and limited, it can be held still, and nothing stays on the card
    when it ends or when its keeper dies. The guard looks into the same cage by its name."""

    LOWER = 0x4000  # below normal: the owner's own windows stay quick while jobs work

    def __init__(self, name=None, watch=False):
        self.held, self.fence = set(), 0
        self.handle = _kernel.OpenJobObjectW(0x4, False, name) if watch else _kernel.CreateJobObjectW(None, name)
        if not watch:
            self.limit(0)

    def limit(self, commit_mb):
        """The programs of this job end when their keeper ends. Together they never get more than `commit_mb` promised memory (0 = no limit):
        one job that asks for too much then fails alone, before Windows refuses memory to everybody."""
        info = ctypes.create_string_buffer(144)
        struct.pack_into("<I", info, 16, 0x2000 | (0x200 if commit_mb else 0))
        struct.pack_into("<Q", info, 120, int(commit_mb) * MB)
        if not _kernel.SetInformationJobObject(self.handle, 9, info, 144):
            raise ctypes.WinError(ctypes.get_last_error())
        self.fence = commit_mb

    def start(self, command, lower=True, **more):
        flags = more.pop("creationflags", 0) | (self.LOWER if lower else 0)
        process = subprocess.Popen(command, creationflags=flags | 0x4, **more)  # asleep until it is in the cage
        caged = _kernel.AssignProcessToJobObject(self.handle, int(process._handle))
        _nt.NtResumeProcess(int(process._handle))
        if not caged:
            print("gpu-pool: warning, this job could not be kept together; its memory cannot be measured", flush=True)
        return process

    def pids(self):
        buffer = ctypes.create_string_buffer(8 + 8 * 4096)
        if not self.handle or not _kernel.QueryInformationJobObject(self.handle, 3, buffer, len(buffer), None):
            return []
        return list(struct.unpack_from(f"<{struct.unpack_from('<I', buffer, 4)[0]}Q", buffer, 8))

    def peak_commit(self):
        info = ctypes.create_string_buffer(144)
        _kernel.QueryInformationJobObject(self.handle, 9, info, 144, None)
        return struct.unpack_from("<Q", info, 136)[0] / MB

    def hold_still(self):
        """Stops every program of the job where it is and lets Windows move its memory away. Nothing is lost."""
        for _ in range(5):  # a program may start another one while it is being stopped
            new = [p for p in self.pids() if p not in self.held]
            if not new:
                break
            for pid in new:
                if self._each(pid, _nt.NtSuspendProcess):
                    self.held.add(pid)
        for pid in self.held:
            give_back_unused(pid)

    def go_on(self):
        for pid in list(self.held):
            self._each(pid, _nt.NtResumeProcess)
        self.held.clear()

    @staticmethod
    def _each(pid, act):
        handle = _kernel.OpenProcess(0x0800, False, pid)  # suspend and resume
        if not handle:
            return False
        wrong = act(handle)
        _kernel.CloseHandle(handle)
        return not wrong

    def end(self):
        _kernel.TerminateJobObject(self.handle, 1)

    def close(self):
        if self.handle:
            _kernel.CloseHandle(self.handle)
            self.handle = None


if __name__ == "__main__":
    print(Card().read(), ram(), {k: round(v) for k, v in kernel().items()}, f"page file can grow by {page_file_room()} MB", sep="\n")
    names = programs()
    for pid, (card, shared) in sorted(CardUsers().read().items(), key=lambda x: -x[1][0])[:8]:
        print(f"{names.get(pid, {}).get('name', pid):30} {card:6.0f} MB on the card, {shared:6.0f} MB of the PC's memory")
