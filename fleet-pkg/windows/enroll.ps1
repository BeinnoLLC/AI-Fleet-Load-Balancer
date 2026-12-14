# OpenJev PC node enrollment + supervisor. Fetched from the site VM by the Gizmo client task on every boot/login.
# The PCs revert their drives on reboot, so EVERYTHING lives in a work folder and is rebuilt each boot from the
# VM's LAN cache. Idempotent; one instance only; nothing here touches Defender, UAC or the firewall except one
# narrowly scoped inbound rule (TCP 11434 from the VM only).
$ErrorActionPreference = 'Continue'
$Site = '__SITE_URL__'
$Work = Join-Path $env:ProgramData 'OpenJevFleet'
$null = New-Item -ItemType Directory -Force -Path $Work, "$Work\node", "$Work\idle"
$mutex = New-Object System.Threading.Mutex($false, 'Global\OpenJevNodeEnroll')
if (-not $mutex.WaitOne(0)) { return }          # already running
function Log($m) { Add-Content -Path "$Work\node\agent.log" -Value ("{0} {1}" -f (Get-Date -Format s), $m) }
$vmHost = ([Uri]$Site).Host
$elevated = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
function Get-Gpus {
  $smi = @("$env:SystemRoot\System32\nvidia-smi.exe", "$env:ProgramFiles\NVIDIA Corporation\NVSMI\nvidia-smi.exe") | Where-Object { Test-Path $_ } | Select-Object -First 1
  if (-not $smi) { return @() }
  & $smi --query-gpu=index,name,memory.total --format=csv,noheader,nounits | ForEach-Object { $p = $_ -split ',\s*'; @{ index = [int]$p[0]; name = $p[1]; memory_total_mb = [double]$p[2] } }
}
function Enroll {
  $mac = (Get-NetAdapter -Physical | Where-Object Status -eq 'Up' | Select-Object -First 1).MacAddress -replace '[-:]', ''
  $body = @{ hostname = $env:COMPUTERNAME; mac = $mac; user = (Get-CimInstance Win32_ComputerSystem).UserName; os = (Get-CimInstance Win32_OperatingSystem).Caption
             gpus = @(Get-Gpus); persistent = $false; elevated = $elevated } | ConvertTo-Json -Depth 4
  Invoke-RestMethod -Method Post -Uri "$Site/site/enroll" -Body $body -ContentType 'application/json' -TimeoutSec 15
}
function Fetch($name, $dest) {   # LAN cache; resumable enough for 1-2 GB (retry whole file on failure)
  for ($i = 0; $i -lt 3; $i++) { try { Invoke-WebRequest -Uri "$Site/pc/assets/$name" -OutFile $dest -UseBasicParsing -TimeoutSec 900; return $true } catch { Start-Sleep 5 } }
  return $false
}
# ---- wait until the VM says this PC should run a node (Install button / install-all) ----
$r = $null
while ($true) {
  try { $r = Enroll; if ($r.install) { break } } catch { Log "enroll: $_" }
  Start-Sleep 30
}
if (-not $elevated) { Log 'not elevated: cannot add firewall rule / run services reliably'; }
# ---- runtime: python (embeddable), ollama (portable zip), node agent ----
if (-not (Test-Path "$Work\python\python.exe")) { if (Fetch 'python-embed.zip' "$Work\python.zip") { Expand-Archive "$Work\python.zip" "$Work\python" -Force } }
if (-not (Test-Path "$Work\ollama\ollama.exe")) { if (Fetch 'ollama-windows-amd64.zip' "$Work\ollama.zip") { Expand-Archive "$Work\ollama.zip" "$Work\ollama" -Force } }
Invoke-WebRequest -Uri "$Site/pc/node.zip" -OutFile "$Work\node.zip" -UseBasicParsing
Expand-Archive "$Work\node.zip" "$Work\app" -Force
# python embeddable ignores PYTHONPATH unless _pth allows it: add the app dir
Get-ChildItem "$Work\python\python*._pth" | ForEach-Object { if (-not (Select-String -Path $_ -Pattern 'app' -Quiet)) { Add-Content $_ "..\app" } }
@"
FLEET_SITE_URL=$Site
FLEET_NODE_DIR=$Work\node
OLLAMA_MODELS=$Work\models
FLEET_ALLOW_FROM=$vmHost
"@ | Set-Content "$Work\node\node.env"
if ($elevated) {
  Remove-NetFirewallRule -Name 'OpenJevNode' -ErrorAction SilentlyContinue
  New-NetFirewallRule -Name 'OpenJevNode' -DisplayName 'OpenJev node (site VM only)' -Direction Inbound -Protocol TCP -LocalPort 11434 -RemoteAddress $vmHost -Action Allow -Profile Any | Out-Null
  # per-user idle helper (works on Home and Pro): runs inside every logged-on session
  Unregister-ScheduledTask -TaskName 'OpenJevIdle' -Confirm:$false -ErrorAction SilentlyContinue
  $act = New-ScheduledTaskAction -Execute "$Work\python\pythonw.exe" -Argument "$Work\app\fleet_idle.py"
  Register-ScheduledTask -TaskName 'OpenJevIdle' -Action $act -Trigger (New-ScheduledTaskTrigger -AtLogOn) -Principal (New-ScheduledTaskPrincipal -GroupId 'BUILTIN\Users') -Force | Out-Null
  Start-ScheduledTask -TaskName 'OpenJevIdle'
}
# KEEP_ALIVE 10m: a model a request brought in expires after 10 idle minutes; the agent keeps the PC's group default
# loaded itself (keep_alive -1 per load, re-checked every minute) and unloads everything when a customer arrives.
function Start-Ollama {
  $env:OLLAMA_HOST = '127.0.0.1:11435'; $env:OLLAMA_MODELS = "$Work\models"; $env:OLLAMA_NUM_PARALLEL = '1'; $env:OLLAMA_MAX_LOADED_MODELS = '1'
  $env:OLLAMA_FLASH_ATTENTION = '1'; $env:OLLAMA_KV_CACHE_TYPE = 'q8_0'; $env:OLLAMA_KEEP_ALIVE = '10m'; $env:OLLAMA_CONTEXT_LENGTH = '8192'
  Start-Process -FilePath "$Work\ollama\ollama.exe" -ArgumentList 'serve' -WindowStyle Hidden -PassThru
}
function Start-Agent {
  $env:FLEET_NODE_CONF = "$Work\node\node.env"; $env:PYTHONUTF8 = '1'
  $p = Start-Process -FilePath "$Work\python\python.exe" -ArgumentList "$Work\app\fleet_nodeagent.py" -WindowStyle Hidden -PassThru -RedirectStandardError "$Work\node\agent.err"
  try { $p.PriorityClass = 'BelowNormal' } catch { }   # the model copy must never slow a customer down
  $p
}
$ol = Start-Ollama; $ag = Start-Agent
# ---- supervisor ----
while ($true) {
  Start-Sleep 15
  if ($ag.HasExited) {
    if ($ag.ExitCode -eq 90) {   # removed from the panel
      Stop-Process -Id $ol.Id -Force -ErrorAction SilentlyContinue
      Remove-NetFirewallRule -Name 'OpenJevNode' -ErrorAction SilentlyContinue
      Unregister-ScheduledTask -TaskName 'OpenJevIdle' -Confirm:$false -ErrorAction SilentlyContinue
      Log 'removed by site VM'; break
    }
    $ag = Start-Agent
  }
  if ($ol.HasExited) { $ol = Start-Ollama }
  if (Test-Path "$Work\node\update.flag") { Remove-Item "$Work\node\update.flag"; Stop-Process -Id $ag.Id -Force -ErrorAction SilentlyContinue; Stop-Process -Id $ol.Id -Force -ErrorAction SilentlyContinue; $mutex.ReleaseMutex(); Invoke-Expression ((New-Object Net.WebClient).DownloadString("$Site/pc/enroll.ps1")); return }
  if (Test-Path "$Work\node\restart.flag") { Remove-Item "$Work\node\restart.flag"; Stop-Process -Id $ol.Id -Force -ErrorAction SilentlyContinue; Stop-Process -Id $ag.Id -Force -ErrorAction SilentlyContinue; $ol = Start-Ollama; $ag = Start-Agent }
}
