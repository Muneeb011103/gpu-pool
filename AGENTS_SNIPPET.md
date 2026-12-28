# Graphics card, memory and Google Colab (shared by all agents on this PC)

- Start every program that uses the graphics card (Blender, renderers, local AI models, CUDA), and every other program that needs more than 2 GB of memory or runs for long on many cores, through the global command `gpu-pool`, never directly. Several projects share this PC; without the queue it has crashed.
- `gpu-pool run --vram 4 --ram 3 --minutes 20 -- <command>` waits for a place, runs the command and gives the place back. Its exit code is the command's own. `--vram` and `--ram` are GB. `--vram 0 --cores 4` is work for the processor only. Add `--light` for short or small work.
- Say `--can-resume` whenever the program skips results that are already there, and make long programs work that way. Such a job loses nothing when it must stop, move or start again.
- Do not spend tokens on watching. Start `gpu-pool run ...` as a background command, or use `gpu-pool submit ...` and then one `gpu-pool wait <number> --for 50`: it sleeps and prints only the result. Never check in a loop.
- A job "held still" is not broken: memory is short, and it goes on by itself. Do not kill or restart it.
- `gpu-pool status` shows card, memory, queue and Colab once. Never call `nvidia-smi` or NVML yourself: it wakes the sleeping card, which with little free memory can crash the PC.
- Google Colab: add `--colab "<linux command>" --send <files> --fetch <result folder>`. The pool rents the cheapest fitting card, shares it between jobs and closes it. Never open Colab machines by hand. Units are the owner's money: say what a job will cost before one that needs more than 5 units.
