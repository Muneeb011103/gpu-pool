# gpu-pool

One queue for the graphics card, the memory and Google Colab of a Windows PC. Every project, every AI agent and every window starts its heavy work with the same command. Work starts only when there is room, a job that grows too big is held still instead of crashing the PC, and work that was interrupted goes on by itself.

It was made for one laptop with an 8 GB card and 16 GB of memory on which several video projects and several AI agents work at the same time, after that laptop crashed three times in one day.

```
gpu-pool run --vram 4 --ram 3 --minutes 20 -- python render.py scene_1
```

## What it does

- **Only one place decides.** All jobs of all projects stand in one list. A job says how much card memory and normal memory it needs. The place is reserved in the same moment it is given, so two jobs can never get the same free memory.
- **It keeps the PC alive.** A small guard program looks at card memory, real memory, the page file and memory locked by drivers. When memory gets short, nothing new starts; then one job is held still (its memory moves to the page file, nothing is lost); only when that is not enough does a job go back into the queue.
- **It learns.** What a program really used is remembered. A job that asked for 2 GB and used 4 GB gets a place of 4 GB next time, by itself.
- **It loses no work.** A submitted job starts again after a crash or restart of the PC. A job that can resume goes on where it stopped. What a rented machine has finished comes home every few minutes.
- **It is fair.** Projects take turns. Small jobs may go before a big one, but not for ever.
- **It uses Google Colab with care.** Jobs are collected until renting is worth it. The cheapest card that fits is taken, shared by several jobs, changed for a better one when that saves money or much time, and closed at once when there is no work. There is a limit for every day, and a machine that hears nothing from the PC closes itself.
- **Waiting costs nothing.** `gpu-pool wait 12` sleeps and prints only the result. An AI agent spends no tokens while it waits.
- **It never wakes a sleeping card just to look.** On the laptop this was made for, that was the most likely trigger of the crashes (see below).

## Install

Windows 10 or 11, an NVIDIA card, Python 3.12 or newer. No packages and no administrator rights are needed.

```powershell
git clone <this repository> gpu-pool
cd gpu-pool
powershell -ExecutionPolicy Bypass -File install.ps1 -AgentGate
gpu-pool doctor
```

The installer makes the command `gpu-pool`, and starts the guard now and with every start of Windows. `-AgentGate` adds a check to Claude Code: an agent that is about to start Blender directly, or `nvidia-smi`, is told to use the queue. Leave it out if you do not use Claude Code. `install.ps1 -Remove` takes everything away again.

`gpu-pool doctor` looks at the PC and says what should be better, for example a page file that is too small, or Docker allowed to take most of the memory.

**Tell your agents.** Put the text of [AGENTS_SNIPPET.md](AGENTS_SNIPPET.md) into the global instructions of your agents (`CLAUDE.md`, `AGENTS.md`, `GEMINI.md`).

## Use

| Command | What it does |
|---|---|
| `gpu-pool run --vram 4 --ram 3 --minutes 20 -- <command>` | waits for a place, runs the command, gives the place back; ends with the command's own code |
| `gpu-pool submit ... -- <command>` | the same, but goes on by itself, also when the window closes or the PC restarts; prints a number |
| `gpu-pool wait 12 --for 50` | sleeps until number 12 has ended, or 50 minutes are over (code 75) |
| `gpu-pool status`, `status --json`, `live` | the picture of card, memory, queue and Colab: once, for programs, or live |
| `gpu-pool log 12`, `list`, `cancel 12`, `first 12`, `again 12` | what a job said; the last jobs; stop one; put one first; do one again |
| `gpu-pool colab`, `colab close` | units left and what the last machines cost; end every rented machine |
| `gpu-pool doctor`, `crashes` | is everything set up well; what ran before each crash of the PC |

| Word | Meaning |
|---|---|
| `--vram 4` | GB on the card. `--vram 0` is work for the processor only; it does not wait for the card |
| `--ram 3` | GB of normal memory (1.5 when not given) |
| `--cores 4` | processor cores it keeps busy |
| `--minutes 20` | about how long it takes; `--longest 60` ends it after that time |
| `--light` | short or small work that does not fill the card: one still, a layout check, a small model |
| `--can-resume` | the job goes on where it stopped when its result folder is still there. The most useful word of all: such a job can be moved, sent back and restarted without loss |
| `--done-files "out/*.png" --of 240` | how far it is. Otherwise words like `56%` or `frame 30/120` in its output are used |
| `--once` | never start it a second time |
| `--name`, `--project`, `--cwd` | for the list; the folder it runs in |

A job that starts `gpu-pool run` again inside itself runs that step in the place it already has.

### Your own program

A job can read `GPU_POOL_TRY` (1, 2, 3 ...) to see that it was started again. Make long programs resumable: write each finished frame or part to a file, and skip what is there. Write to `name.part` and rename it at the end, so a half-written file is never taken for a finished one.

## How it decides

The decisions are plain functions in `rules.py` (who may start, what to rent) and `pressure.py` (what to do when memory runs out). All numbers are in `settings.json`; your own go into `settings.local.json`.

| Situation | What happens |
|---|---|
| 6 GB runs, a 3 GB job comes | it waits until there is room |
| 4 GB runs, a light 2 GB job comes | it starts beside it |
| a second full render comes while the card is over 60% busy | it waits. Measured: two renders at once take twice as long, so nothing is won |
| the card is full, work for the processor comes | it starts; the two do not wait for each other |
| a job keeps 6 GB but has used only 1 GB for minutes | the unused part is lent, but only to light jobs and jobs that can resume |
| a job has grown from 2 GB to 4 GB and memory is short | it is the one that is held still, not the others. It goes on when its memory fits again |
| holding is not enough, or takes longer than 15 minutes | the job that loses least goes back into the queue and asks for its real need |
| one program takes memory without end | it is stopped by a limit of Windows before the PC runs dry |
| a job needs more than this PC has | refused at once, or sent to Colab when it has a Colab command |
| memory is full of idle programs, also when no job waits or runs | they are asked to give back what they do not use, before the PC runs dry |
| drivers hold 4 GB or more locked | nothing new starts on this card until the PC is restarted; some program leaves memory behind (`leak_test.py` finds it) |
| the PC crashed | submitted jobs start again, jobs on rented machines go on. A job that was running during two crashes is not started a third time |
| the PC has just come back from a crash | nothing heavy starts in the first 10 minutes after the sign-in, when Windows and all self-starting programs take their memory. For a day, a sleeping card is woken only with twice the usual free memory |
| the window or agent of a `run` is closed | all programs of that job end and the place is free |
| the code of gpu-pool is changed | the guard first tries the new code in a program of its own; when it fails, the old one goes on |
| the guard dies | held jobs wake up, jobs measure for themselves, and the next look starts a new guard |

**After a crash of the PC** `gpu-pool crashes` shows Windows' stop code, which jobs were there, and the last measurements before it. These are written to disk every few seconds.

## Google Colab

Optional. You need a Colab plan with compute units and Google's own `google-colab-cli` in an environment of its own:

```powershell
python -m venv C:\venvs\colab
C:\venvs\colab\Scripts\pip install google-colab-cli
C:\venvs\colab\Scripts\colab.exe sessions
```

The last line opens Google's sign-in once. Then write `settings.local.json` beside `settings.json`:

```json
{"colab": {"python": "C:/venvs/colab/Scripts/python.exe"}}
```

A job for Colab names the Linux command, the files to send and the folder to bring home:

```
gpu-pool submit --vram 5 --minutes 40 --can-resume --colab "python3 render.py --out out" --send render.py assets --fetch out
```

With a local command after `--` as well, the pool takes the better place. `--cards L4,T4` limits the cards. The price is printed first.

| Situation | What happens |
|---|---|
| a few small jobs wait | nothing is rented yet. A machine is rented when the jobs fill 80% of a card, when there is so much work that starting the machine is at most a fifth of the paid time, or after 10 minutes |
| which card | the one that does all waiting jobs together for the fewest units |
| 45 minutes of work are in line | a second machine is tried; when Google refuses it, one is used for a day |
| a faster or cheaper card would do the rest better | the work moves there, but only when everything counted together is worth it, no running job is nearly ready, and every running job can resume. Otherwise only the waiting jobs go to the new card |
| the card of this PC becomes free first | a job with a local command comes back and runs here for nothing |
| no work is left | the machine is closed after 30 seconds |
| the PC crashes or goes offline | the machine works on until about 0.7 units are used, then closes itself. The PC takes it over again when it is back in time |
| Google has no free card | asked again after 3, 6, 12, then every 15 minutes |
| money | 10 units are never spent, one job costs at most 15, one day at most 25 (all in `settings.json`) |

## The crashes this was made for

All three had the stop code 0x10E (`VIDEO_MEMORY_MANAGEMENT_INTERNAL`) with the first value 0x2D. In the two files with a full call list, Windows was setting up the card's memory window again (`InitPagingProcessVaSpace`, `MapCpuHostAperture`), the driver refused, and Windows stopped. That happens when a card is used again after it slept. A program had left 7 GB of memory locked in the driver, so almost no real memory was free, and several waiting programs woke the sleeping card every few seconds only to ask how full it was. That this combination is the cause is very probable, not proven.

So gpu-pool asks Windows whether the card is awake before it asks the driver anything, never wakes a sleeping card to look, wakes it for a job only when enough memory is free, and stops new work when drivers hold too much memory. `nvidia-smi` wakes the card too: use `gpu-pool status`.

After a crash, choose **Restart**, not **Shut down**: with Windows' fast startup, "Shut down" keeps the drivers' state.

## Docker and WSL

Their virtual machine may take half of the PC's memory by default, and it keeps much of what it once took. On a PC with 16 GB, write this into `.wslconfig` in your user folder, and start Docker only when you need it:

```
[wsl2]
memory=4GB
swap=4GB
```

Look twice whether Docker starts by itself: besides Windows' own list, some PC makers' tools keep one of their own as scheduled tasks. `gpu-pool doctor` shows both the limit and such a task.

## Limits

- Nobody can force a program to use the queue. A program that goes straight to the card is seen, and its memory is respected, but it is not held back.
- Holding a job still frees normal memory. Card memory is only freed when Windows needs it for others.
- How fast each Colab card is compared with your PC is a guess in `settings.json` until some jobs have been measured.
- Colab machines run Linux. A Windows program needs a Linux version for it.
- If another program on your PC has its own lock for the card (a named Windows mutex), put its name into `other_lock`; gpu-pool then takes turns with it.

## Files and tests

`gpu_pool.py` the command. `runner.py` the life of one job. `guard.py` looks after everything. `rules.py`, `pressure.py` the decisions. `measure.py` reads card and memory. `store.py` the list of jobs. `blackbox.py` what was going on before a crash. `colab_keeper.py` rents and closes machines. `colab_worker.py` runs on the rented machine. `agent_gate.py` the check for Claude Code. `leak_test.py` finds a program that leaves memory behind. `state/` holds the list and the logs and is never published.

```
python tests/test_rules.py
python tests/test_pressure.py
python tests/test_life.py                          real programs in private queues with a pretended PC, about a minute
<python of the Colab environment> tests/test_keeper.py          rents nothing
```

MIT licence.
