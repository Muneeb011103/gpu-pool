<#
Installs gpu-pool for the present Windows user. No administrator rights are needed.

  powershell -ExecutionPolicy Bypass -File install.ps1                  the command `gpu-pool`, and the guard at every start of Windows
  powershell -ExecutionPolicy Bypass -File install.ps1 -AgentGate       also the gate for Claude Code (agents cannot start Blender past the queue)
  powershell -ExecutionPolicy Bypass -File install.ps1 -Remove          takes all of this away again; the job list and the logs stay
#>
param([switch]$AgentGate, [switch]$Remove, [string]$Python = "", [string]$CommandFolder = "$HOME\.local\bin")
$ErrorActionPreference = "Stop"
$here = $PSScriptRoot
$startup = Join-Path ([Environment]::GetFolderPath("Startup")) "gpu-pool guard.lnk"
$commands = @("$CommandFolder\gpu-pool.cmd", "$CommandFolder\gpu-pool")
$claude = @("$HOME\.claude\settings.json") + @(Get-ChildItem "$HOME\.claude-accounts\*\settings.json" -ErrorAction SilentlyContinue | ForEach-Object FullName)

if (-not $Python) {
    $found = Get-Command python, python3 -ErrorAction SilentlyContinue | Where-Object { $_.Source -notlike "*WindowsApps*" } | Select-Object -First 1
    if (-not $found) { throw "No Python was found. Install Python 3.12 or newer, or give -Python <path to python.exe>." }
    $Python = $found.Source
}
& $Python -c "import sys; sys.exit(sys.version_info < (3, 12))"
if ($LASTEXITCODE) { throw "gpu-pool needs Python 3.12 or newer: $Python" }

if ($Remove) {
    & $Python -X utf8 "$here\agent_gate.py" remove @claude
    Remove-Item $startup, $commands[0], $commands[1] -ErrorAction SilentlyContinue
    "Removed. The guard ends at the next restart of Windows."
    return
}

New-Item -ItemType Directory -Force $CommandFolder | Out-Null
[IO.File]::WriteAllText($commands[0], "@echo off`r`n`"$Python`" -X utf8 `"$here\gpu_pool.py`" %*`r`n")
$drive = { param($p) $p = $p -replace "\\", "/"; if ($p -match "^([A-Za-z]):(.*)$") { "/" + $Matches[1].ToLower() + $Matches[2] } else { $p } }
[IO.File]::WriteAllText($commands[1], "#!/bin/sh`nexec `"$(& $drive $Python)`" -X utf8 `"$($here -replace '\\', '/')/gpu_pool.py`" `"`$@`"`n")

$link = (New-Object -ComObject WScript.Shell).CreateShortcut($startup)
$quiet = Join-Path (Split-Path $Python) "pythonw.exe"
$link.TargetPath = if (Test-Path $quiet) { $quiet } else { $Python }
$link.Arguments = "-X utf8 `"$here\guard.py`" start"
$link.WorkingDirectory = $here
$link.WindowStyle = 7
$link.Description = "Looks after the shared queue for the graphics card and the memory"
$link.Save()
& $link.TargetPath -X utf8 "$here\guard.py" start

if ($AgentGate) { & $Python -X utf8 "$here\agent_gate.py" install @claude }
if (($env:PATH -split ";") -notcontains $CommandFolder) { "Add $CommandFolder to your PATH, so that every window finds the command gpu-pool." }
"Installed. Try: gpu-pool doctor"
