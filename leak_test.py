"""Does a program leave memory locked in a driver after it has ended? python leak_test.py <times> -- <command>     (free of the card's queue: start it through gpu-pool)"""

import subprocess, sys, time
import measure

times, command = int(sys.argv[1]), sys.argv[sys.argv.index("--") + 1 :]
first = measure.driver_locked()
for n in range(times):
    before, began = measure.driver_locked(), time.time()
    code = subprocess.run(command, capture_output=True).returncode
    took = time.time() - began
    time.sleep(3)
    after = measure.driver_locked()
    print(
        f"run {n + 1}: code {code}, {took:.1f} s, locked by drivers {before:.0f} -> {after:.0f} MB ({after - before:+.0f})",
        flush=True,
    )
