# Gizmo client task "openjev-node-enroll" (runs on every PC at startup and login). Tiny on purpose: the real logic
# lives on the site VM and is fetched fresh every time, so updating it never needs a change in Gizmo.
$ErrorActionPreference = 'SilentlyContinue'
try { Invoke-Expression ((New-Object Net.WebClient).DownloadString('__SITE_URL__/pc/enroll.ps1')) } catch { }
