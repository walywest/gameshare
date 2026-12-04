# Runs elevated on the PC (one UAC prompt): starts a game installer from a
# follower's share and keeps it, and every process it starts, at the priority
# in control.txt, re-applied every 5 s. Without elevation the installer (which
# runs as admin) couldn't be re-prioritised mid-run.
#
#   control.txt  (written by the user or by the homelab agent, read here):
#     priority=Idle|BelowNormal|Normal|AboveNormal
#     affinity=0xF00            logical CPUs as a hex mask (0xFFF = all 12)
#     eco=1|0                   Windows efficiency mode (EcoQoS) on the processes
#     io=0|1|2                  disk priority: 0 very low, 1 low, 2 normal
#   status.txt   what's applied now, the processes, CPU time; log.txt  a history.
param(
  [string]$Setup = '\\192.168.1.6\gta6\setup.exe',
  [string]$Dir = 'C:\Games\Grand Theft Auto VI',
  [string]$State = "$env:LOCALAPPDATA\homelab-install"
)
$ErrorActionPreference = 'Stop'
New-Item -ItemType Directory -Force -Path $State | Out-Null
$control = Join-Path $State 'control.txt'
$statusf = Join-Path $State 'status.txt'
$logf = Join-Path $State 'log.txt'
function Log($m) { Add-Content -Path $logf -Value ("{0:yyyy-MM-dd HH:mm:ss} {1}" -f (Get-Date), $m) }
if (-not (Test-Path $control)) { Set-Content $control "priority=Idle`naffinity=0xF00`neco=1`nio=0" }

Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public static class Throttle {
  [StructLayout(LayoutKind.Sequential)]
  struct PPTS { public uint Version; public uint ControlMask; public uint StateMask; }
  [DllImport("kernel32.dll", SetLastError=true)]
  static extern bool SetProcessInformation(IntPtr h, int cls, ref PPTS info, int size);
  [DllImport("ntdll.dll")]
  static extern int NtSetInformationProcess(IntPtr h, int cls, ref int info, int size);
  public static bool Eco(IntPtr h, bool on) {
    var s = new PPTS { Version = 1, ControlMask = 1, StateMask = on ? 1u : 0u };
    return SetProcessInformation(h, 4, ref s, Marshal.SizeOf(typeof(PPTS)));
  }
  public static int Io(IntPtr h, int prio) { return NtSetInformationProcess(h, 33, ref prio, 4); }
}
'@

function Read-Control {
  $c = @{ priority = 'Idle'; affinity = 0xF00; eco = $true; io = 0 }
  foreach ($line in (Get-Content $control -ErrorAction SilentlyContinue)) {
    if ($line -match '^\s*priority\s*=\s*(Idle|BelowNormal|Normal|AboveNormal)\s*$') { $c.priority = $Matches[1] }
    elseif ($line -match '^\s*affinity\s*=\s*0x([0-9A-Fa-f]{1,3})\s*$') {
      $m = [Convert]::ToInt64($Matches[1], 16) -band 0xFFF
      if ($m -ne 0) { $c.affinity = $m }
    }
    elseif ($line -match '^\s*eco\s*=\s*([01])\s*$') { $c.eco = $Matches[1] -eq '1' }
    elseif ($line -match '^\s*io\s*=\s*([012])\s*$') { $c.io = [int]$Matches[1] }
  }
  $c
}

trap { Log "ERROR: $_"; Set-Content $statusf "failed: $_"; exit 1 }
Log "helper started (admin: $(([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole('Administrators')))"
$psi = New-Object Diagnostics.ProcessStartInfo $Setup
$psi.Arguments = "/SP- /SILENT /NORESTART /DIR=`"$Dir`""
$psi.UseShellExecute = $false          # no zone prompt for a LAN executable; inherits this admin token
$psi.WorkingDirectory = Split-Path $Setup
$root = [Diagnostics.Process]::Start($psi)
Log "started $Setup $($psi.Arguments) as pid $($root.Id)"
$tracked = @{ $root.Id = $root }
$last = ''

while ($true) {
  $c = Read-Control
  # every process started by one we track, however deep
  $all = Get-CimInstance Win32_Process -Property ProcessId, ParentProcessId, Name
  do {
    $added = $false
    foreach ($p in $all) {
      if ($tracked.ContainsKey([int]$p.ParentProcessId) -and -not $tracked.ContainsKey([int]$p.ProcessId)) {
        try { $tracked[[int]$p.ProcessId] = Get-Process -Id $p.ProcessId; $added = $true; Log "tracking $($p.Name) ($($p.ProcessId))" } catch {}
      }
    }
  } while ($added)
  $alive = @()
  foreach ($id in @($tracked.Keys)) {
    $p = $tracked[$id]
    try { $p.Refresh() } catch {}
    if ($p.HasExited) { continue }
    $alive += $p
    try {
      if ($p.PriorityClass -ne $c.priority) { $p.PriorityClass = $c.priority }
      if ([int64]$p.ProcessorAffinity -ne $c.affinity) { $p.ProcessorAffinity = [IntPtr]$c.affinity }
      [void][Throttle]::Eco($p.Handle, $c.eco)
      [void][Throttle]::Io($p.Handle, $c.io)
    } catch { }
  }
  $now = "priority=$($c.priority) affinity=0x{0:X} eco=$([int]$c.eco) io=$($c.io)" -f $c.affinity
  if ($now -ne $last) { Log "applied $now"; $last = $now }
  $cpu = ($alive | ForEach-Object { try { $_.TotalProcessorTime.TotalSeconds } catch { 0 } } | Measure-Object -Sum).Sum
  Set-Content $statusf ("{0:yyyy-MM-dd HH:mm:ss} {1}`nprocesses: {2}`ncpu seconds: {3:N0}" -f (Get-Date), $now,
    (($alive | ForEach-Object { "$($_.ProcessName)($($_.Id))" }) -join ' '), $cpu)
  if (-not $alive) { break }
  Start-Sleep -Seconds 5
}
$root.WaitForExit()
Log "installer exited with code $($root.ExitCode)"
Set-Content $statusf ("{0:yyyy-MM-dd HH:mm:ss} finished, exit code {1}" -f (Get-Date), $root.ExitCode)
