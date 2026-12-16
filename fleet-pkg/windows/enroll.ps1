# OpenJev PC node enrollment + supervisor. Fetched from the site VM by the Gizmo client task on every boot/login.
# The PCs revert their drives on reboot, so EVERYTHING lives in a work folder and is rebuilt each boot from the
# VM's LAN cache. Idempotent; one instance only; nothing here touches Defender, UAC or the firewall except one
# narrowly scoped inbound rule (TCP 11434 from the VM only).
$ErrorActionPreference = 'Continue'
$Site = '__SITE_URL__'
$Work = Join-Path $env:ProgramData 'OpenJevFleet'
$null = New-Item -ItemType Directory -Force -Path $Work, "$Work\node", "$Work\idle"
$mutex = New-Object System.Threading.Mutex($false, 'Global\OpenJevNodeEnroll')
try { $got = $mutex.WaitOne(0) } catch [System.Threading.AbandonedMutexException] { $got = $true }
if (-not $got) { return }          # already running
function Log($m) { Add-Content -Path "$Work\node\agent.log" -Value ("{0} {1}" -f (Get-Date -Format s), $m) }
$vmHost = ([Uri]$Site).Host
$elevated = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
function Get-SmiPath {
  $smi = @("$env:SystemRoot\System32\nvidia-smi.exe", "$env:ProgramFiles\NVIDIA Corporation\NVSMI\nvidia-smi.exe") | Where-Object { Test-Path $_ } | Select-Object -First 1
  if (-not $smi) { $c = Get-Command 'nvidia-smi.exe' -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1; if ($c) { $smi = $c.Path } }
  $smi
}
function Get-Gpus {
  $smi = Get-SmiPath
  if (-not $smi) { return @() }
  try {
    $out = & $smi --query-gpu=index,name,memory.total --format=csv,noheader,nounits 2>$null
    @($out | ForEach-Object {
      $p = $_ -split ',\s*'
      if ($p.Length -ge 3 -and $p[0] -match '^\d+$' -and $p[2] -match '^[\d\.]+$') {
        @{ index = [int]$p[0]; name = $p[1]; memory_total_mb = [double]$p[2] }
      }
    })
  } catch { @() }
}
function Enroll {
  $mac = (Get-NetAdapter -Physical | Where-Object Status -eq 'Up' | Select-Object -First 1).MacAddress -replace '[-:]', ''
  $body = @{ hostname = $env:COMPUTERNAME; mac = $mac; user = (Get-CimInstance Win32_ComputerSystem).UserName; os = (Get-CimInstance Win32_OperatingSystem).Caption
             gpus = @(Get-Gpus); persistent = $false; elevated = $elevated } | ConvertTo-Json -Depth 4
  Invoke-RestMethod -Method Post -Uri "$Site/site/enroll" -Body $body -ContentType 'application/json' -TimeoutSec 15
}
function Fetch($name, $dest, $sha = '') {   # LAN cache; resumable enough for 1-2 GB (retry whole file on failure)
  $u = "$Site/pc/assets/$name"; if ($sha) { $u = $u + '?sha=' + $sha }   # by sha: the build the VM offers THIS PC (canary or stable)
  for ($i = 0; $i -lt 3; $i++) { try { Invoke-WebRequest -Uri $u -OutFile $dest -UseBasicParsing -TimeoutSec 900; return $true } catch { Start-Sleep 5 } }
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
# Each zip is fetched when its exe is missing OR the sha256 recorded at unpack time ($Work\<dir>\.asset-sha256) differs
# from what the VM serves (/pc/node-version "assets"), so a work folder that survives reboots still gets new builds.
# Safe swap: unpack to <dir>.new, check the exe, then rename folders; any failure keeps the current binary.
$SiteAssets = @{}
try {
  $nvUri = "$Site/pc/node-version"; if ($r -and $r.name) { $nvUri = $nvUri + '?pc=' + [Uri]::EscapeDataString([string]$r.name) }   # site name: canary or not
  $nv = Invoke-RestMethod -Uri $nvUri -TimeoutSec 15
  if ($nv.assets) { $nv.assets.PSObject.Properties | ForEach-Object { if ([string]$_.Value -match '^[0-9a-fA-F]{64}$') { $SiteAssets[$_.Name] = ([string]$_.Value).ToLower() } } }
} catch { Log ('node-version: ' + $_.Exception.GetType().Name) }
function Update-Asset($name, $dir, $exe) {
  $dest = Join-Path $Work $dir; $shaFile = Join-Path $dest '.asset-sha256'
  $zip = Join-Path $Work "$dir.zip"; $tmp = Join-Path $Work "$dir.new"
  Get-ChildItem -LiteralPath $Work -Directory -Filter "$dir.old-*" -ErrorAction SilentlyContinue | ForEach-Object { Remove-Item -LiteralPath $_.FullName -Recurse -Force -ErrorAction SilentlyContinue }
  $have = Test-Path -LiteralPath (Join-Path $dest $exe)
  $want = $SiteAssets[$name]; $mine = ''
  if (Test-Path -LiteralPath $shaFile) { $mine = ([string](Get-Content -LiteralPath $shaFile -TotalCount 1)).Trim().ToLower() }
  if ($have -and ((-not $want) -or ($want -eq $mine))) { return }
  if ($have) { Log ('asset ' + $name + ' differs from the site VM (' + $mine + ' -> ' + $want + '): updating') }
  Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue
  if (-not (Fetch $name $zip $want)) { Log ('asset ' + $name + ' download failed, current one kept'); return }
  $got = ''
  try { $got = (Get-FileHash -Algorithm SHA256 -LiteralPath $zip).Hash.ToLower() } catch { }
  if ($want -and ($got -ne $want)) { Log ('asset ' + $name + ' sha256 mismatch, current one kept'); Remove-Item -LiteralPath $zip -Force -ErrorAction SilentlyContinue; return }
  try { Expand-Archive -LiteralPath $zip -DestinationPath $tmp -Force -ErrorAction Stop } catch { Log ('asset ' + $name + ' unpack failed, current one kept: ' + $_.Exception.GetType().Name) }
  Remove-Item -LiteralPath $zip -Force -ErrorAction SilentlyContinue
  if (-not (Test-Path -LiteralPath (Join-Path $tmp $exe))) { Log ('asset ' + $name + ' has no ' + $exe + ', current one kept'); Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue; return }
  if ($got) { Set-Content -LiteralPath (Join-Path $tmp '.asset-sha256') -Value $got -Encoding ASCII }
  $old = $null
  if (Test-Path -LiteralPath $dest) {
    # leftovers still running from the old folder (idle helper, an ollama runner) would block the rename
    Get-Process -ErrorAction SilentlyContinue | Where-Object { $_.Path -and $_.Path.StartsWith($dest + '\', [StringComparison]::OrdinalIgnoreCase) } | Stop-Process -Force -ErrorAction SilentlyContinue
    Start-Sleep -Seconds 2
    $old = "$dir.old-" + (Get-Date -Format 'yyyyMMddHHmmss')
    try { Rename-Item -LiteralPath $dest -NewName $old -ErrorAction Stop } catch { Log ('asset ' + $name + ': ' + $dir + ' in use, current one kept'); Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue; return }
  }
  try { Rename-Item -LiteralPath $tmp -NewName $dir -ErrorAction Stop } catch {
    Log ('asset ' + $name + ' swap failed, previous folder restored')
    if ($old) { Rename-Item -LiteralPath (Join-Path $Work $old) -NewName $dir -ErrorAction SilentlyContinue }
    return
  }
  if ($old) { Remove-Item -LiteralPath (Join-Path $Work $old) -Recurse -Force -ErrorAction SilentlyContinue }
  Log ('asset ' + $name + ' installed ' + $got)
}
Update-Asset 'python-embed.zip' 'python' 'python.exe'
Update-Asset 'ollama-windows-amd64.zip' 'ollama' 'ollama.exe'
Invoke-WebRequest -Uri "$Site/pc/node.zip" -OutFile "$Work\node.zip" -UseBasicParsing
Expand-Archive "$Work\node.zip" "$Work\app" -Force
Remove-Item "$Work\node.zip" -Force -ErrorAction SilentlyContinue
# The agent in node.zip has the NAS mode built in. Site setting legacy_nas_agent (off by default) makes the VM fill in
# an asset name here, and only then is the bundle's agent replaced by that file from the VM's assets folder.
$AgentAsset = '__AGENT_ASSET__'
if ($AgentAsset -and $AgentAsset -notlike '__*') {
  try { Invoke-WebRequest -Uri "$Site/pc/assets/$AgentAsset" -OutFile "$Work\app\fleet_nodeagent.py" -UseBasicParsing -TimeoutSec 60; Log ('agent replaced by site asset ' + $AgentAsset) } catch { Log ('agent asset fetch failed, bundle agent kept: ' + $_.Exception.GetType().Name) }
}
# python embeddable ignores PYTHONPATH unless _pth allows it: add the app dir
Get-ChildItem "$Work\python\python*._pth" | ForEach-Object { if (-not (Select-String -Path $_ -Pattern 'app' -Quiet)) { Add-Content $_ "..\app" } }
# NAS model store. The PC's Ollama reads the classic manifests/ layout only, so it uses a profile store under
# Z:\ollama\profiles (hf.co models of the main store live in manifests-v2, which it cannot read):
#   pc-<site name> (per-PC override, unless it holds .retire: returning to its group) > GPU profile by VRAM
#   ('1660' up to 4500 MB, else '3070') > Z:\ollama.
function Select-ModelsPath {
  try {
    $vram = 0
    $smi = Get-SmiPath
    if ($smi) {
      $line = & $smi --query-gpu=memory.total --format=csv,noheader,nounits 2>$null | Select-Object -First 1
      if ([string]$line -match '^\s*([\d\.]+)') { $vram = [double]$Matches[1] }
    }
    $pcName = ''; if ($r -and $r.name) { $pcName = [string]$r.name }
    if ($pcName) {
      $own = 'Z:\ollama\profiles\pc-' + $pcName
      if (Test-Path -LiteralPath (Join-Path $own '.retire')) { Log ("nas profile {0} is returning to its group (.retire): skipped" -f ('pc-' + $pcName)) }
      elseif (Test-Path -LiteralPath (Join-Path $own 'manifests')) { Log ("nas profile={0} vram_mb={1} path={2}" -f ('pc-' + $pcName), $vram, $own); return $own }
    }
    $prof = '3070'; if ($vram -le 4500) { $prof = '1660' }
    $pp = 'Z:\ollama\profiles\' + $prof
    if (Test-Path -LiteralPath (Join-Path $pp 'manifests')) { Log ("nas profile={0} vram_mb={1} path={2}" -f $prof, $vram, $pp); return $pp }
    Log ("nas profile missing {0}, fallback Z:\ollama" -f $prof)
  } catch { Log ('nas profile select failed: ' + $_.Exception.GetType().Name) }
  return 'Z:\ollama'
}
function Mount-Nas {   # true when the NAS store is readable on Z:
  if (-not (Test-Path 'Z:\ollama\manifests')) {
    try {
      $mp = Start-Process -FilePath 'C:\Windows\System32\mount.exe' -ArgumentList @('-o','casesensitive=yes','\\192.168.1.100\mnt\user\ai-models','Z:') -NoNewWindow -PassThru -RedirectStandardOutput "$Work\node\mount-out.txt" -RedirectStandardError "$Work\node\mount-err.txt" -ErrorAction Stop
      $mountDone = $mp.WaitForExit(45000); if (-not $mountDone) { $mp.Kill() }
      Log ('nas mount waited=' + $mountDone + ' exit=' + $mp.ExitCode)
      Start-Sleep -Seconds 2
    } catch {}
  }
  Test-Path 'Z:\ollama\manifests'
}
function Write-NodeEnv($ModelsPath, $NasOk) {
@"
FLEET_SITE_URL=$Site
FLEET_NODE_DIR=$Work\node
OLLAMA_MODELS=$ModelsPath
FLEET_ALLOW_FROM=$vmHost
"@ | Set-Content "$Work\node\node.env"
  if ($NasOk) { Add-Content "$Work\node\node.env" "FLEET_NAS_MODELS=$ModelsPath" }
}
$ModelsPath = "$Work\models"; $NasOk = $false
try {
  $feat = Get-WindowsOptionalFeature -Online -FeatureName ServicesForNFS-ClientOnly -ErrorAction SilentlyContinue
  if ($feat -and $feat.State -ne 'Enabled') { dism.exe /online /enable-feature /featurename:ServicesForNFS-ClientOnly /all /norestart 2>$null | Out-Null }
  try { $fi = Get-WindowsOptionalFeature -Online -FeatureName ClientForNFS-Infrastructure -ErrorAction Stop; if ($fi.State -ne 'Enabled') { dism.exe /online /enable-feature /featurename:ClientForNFS-Infrastructure /norestart 2>$null | Out-Null } } catch {}
  try { if ((Get-Service NfsClnt -ErrorAction Stop).Status -ne 'Running') { Start-Service NfsClnt -ErrorAction Stop } } catch {}
  $null = Mount-Nas
  Log ('nas check manifests=' + (Test-Path 'Z:\ollama\manifests') + ' modelsPath=' + $ModelsPath)
  if (Test-Path 'Z:\ollama\manifests') { $NasOk = $true; $ModelsPath = 'Z:\ollama'; $ModelsPath = Select-ModelsPath }
} catch { Log ('nas mount check failed: ' + $_.Exception.GetType().Name) }
if ($NasOk) {
  Log 'nas models active (Z: NFS)'
  if (Test-Path "$Work\models") { Remove-Item -LiteralPath "$Work\models" -Recurse -Force -ErrorAction SilentlyContinue }
  $env:OLLAMA_MODELS = $ModelsPath
}
Write-NodeEnv $ModelsPath $NasOk
if ($elevated) {
  Remove-NetFirewallRule -Name 'OpenJevNode' -ErrorAction SilentlyContinue
  New-NetFirewallRule -Name 'OpenJevNode' -DisplayName 'OpenJev node (site VM only)' -Direction Inbound -Protocol TCP -LocalPort 11434 -RemoteAddress $vmHost -Action Allow -Profile Any | Out-Null
  # per-user idle helper (works on Home and Pro): runs inside every logged-on session
  Unregister-ScheduledTask -TaskName 'OpenJevIdle' -Confirm:$false -ErrorAction SilentlyContinue
  $act = New-ScheduledTaskAction -Execute "$Work\python\pythonw.exe" -Argument "$Work\app\fleet_idle.py"
  Register-ScheduledTask -TaskName 'OpenJevIdle' -Action $act -Trigger (New-ScheduledTaskTrigger -AtLogOn) -Principal (New-ScheduledTaskPrincipal -GroupId 'BUILTIN\Users') -Force | Out-Null
  Start-ScheduledTask -TaskName 'OpenJevIdle'
}
# NAS-first: OLLAMA_MODELS is the shared NFS store (Z:\ollama) when it mounted, else the local work folder.
# KEEP_ALIVE 10m: a model a request brought in expires after 10 idle minutes; the agent keeps the PC's group default
# loaded itself (keep_alive -1 per load, re-checked every minute) and unloads everything when a customer arrives.
function Start-Ollama {
  $env:OLLAMA_HOST = '127.0.0.1:11435'; $env:OLLAMA_MODELS = $ModelsPath; $env:OLLAMA_NUM_PARALLEL = '1'; $env:OLLAMA_MAX_LOADED_MODELS = '1'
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
# NAS not up at start: retried every 60 s; on recovery (no request on :11434) switch to the NAS profile store,
# check Ollama lists models within ~30 s, else go back to the previous node.env and local models. Every 20 cycles
# a NAS that disappeared is marked lost (and retried the same way).
$cycle = 0; $nasRetryAt = (Get-Date).AddSeconds(60)
# ---- supervisor ----
while ($true) {
  Start-Sleep 15
  $cycle++
  if ($NasOk -and ($cycle % 20 -eq 0) -and -not (Test-Path 'Z:\ollama\manifests')) { $NasOk = $false; $nasRetryAt = Get-Date; Log 'nas lost: Z:\ollama\manifests missing' }
  if ((-not $NasOk) -and ((Get-Date) -ge $nasRetryAt)) {
    $nasRetryAt = (Get-Date).AddSeconds(60)
    if (Mount-Nas) {
      $busy = $false
      try { $busy = @(Get-NetTCPConnection -LocalPort 11434 -State Established -ErrorAction SilentlyContinue).Count -gt 0 } catch { }
      if ($busy) { Log 'nas back, switch waits: a request is in flight' } else {
        $envFile = "$Work\node\node.env"; $envBak = Get-Content -LiteralPath $envFile -Raw -ErrorAction SilentlyContinue
        $oldPath = $ModelsPath; $localBak = "$Work\models.nas-switch"
        Stop-Process -Id $ag.Id -Force -ErrorAction SilentlyContinue; Stop-Process -Id $ol.Id -Force -ErrorAction SilentlyContinue
        Start-Sleep -Seconds 2
        Remove-Item -LiteralPath $localBak -Recurse -Force -ErrorAction SilentlyContinue
        if (Test-Path -LiteralPath "$Work\models") { try { Rename-Item -LiteralPath "$Work\models" -NewName 'models.nas-switch' -ErrorAction Stop } catch { } }
        $ModelsPath = Select-ModelsPath
        Write-NodeEnv $ModelsPath $true
        $ol = Start-Ollama
        $tagsOk = $false
        for ($i = 0; $i -lt 15; $i++) { Start-Sleep -Seconds 2; try { $null = Invoke-RestMethod -Uri 'http://127.0.0.1:11435/api/tags' -TimeoutSec 5; $tagsOk = $true; break } catch { } }
        if ($tagsOk) {
          $NasOk = $true
          Remove-Item -LiteralPath $localBak -Recurse -Force -ErrorAction SilentlyContinue
          Log ('nas recovered: models ' + $ModelsPath)
        } else {
          Stop-Process -Id $ol.Id -Force -ErrorAction SilentlyContinue
          if ($envBak) { Set-Content -LiteralPath $envFile -Value $envBak -NoNewline }
          if ((Test-Path -LiteralPath $localBak) -and -not (Test-Path -LiteralPath "$Work\models")) { Rename-Item -LiteralPath $localBak -NewName 'models' -ErrorAction SilentlyContinue }
          $ModelsPath = $oldPath
          $ol = Start-Ollama
          Log 'nas switch failed: Ollama did not list models, previous node.env and local models restored'
        }
        $ag = Start-Agent
      }
    }
  }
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
