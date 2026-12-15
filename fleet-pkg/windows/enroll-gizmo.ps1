# Gizmo client task "openjev-node-enroll" (runs on every PC at startup and login). Tiny on purpose: the real logic
# lives on the site VM and is fetched fresh every time, so updating it never needs a change in Gizmo.
# The VM may not answer yet right after a PC boots: retry for two minutes, then run the downloaded script.
$ErrorActionPreference = 'Continue'
$dst = 'C:\ProgramData\OpenJevFleet\node\enroll-boot.ps1'
try { New-Item -ItemType Directory -Force -Path 'C:\ProgramData\OpenJevFleet\node' | Out-Null } catch {}
for ($i = 0; $i -lt 12; $i++) { try { Invoke-WebRequest -Uri '__SITE_URL__/pc/enroll.ps1' -OutFile $dst -UseBasicParsing -TimeoutSec 30; break } catch { Start-Sleep 10 } }
if (Test-Path -LiteralPath $dst) { & $dst }
