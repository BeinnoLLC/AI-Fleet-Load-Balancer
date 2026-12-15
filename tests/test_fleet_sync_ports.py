"""fleet-sync.sh: per-host Ollama daemon ports come from config (Vulcan = per-GPU :11436/:11437), not a hard-coded :11435."""
import re
import subprocess
from pathlib import Path

FLEET = Path(__file__).resolve().parent.parent / "fleet"
SYNC = (FLEET / "fleet-sync.sh").read_text()


def _ports(host, ports_env):
    fn = re.search(r"^daemon_ports\(\) \{.*?^\}", SYNC, re.S | re.M).group(0)
    out = subprocess.run(["bash", "-c", fn + f'\nFLEET_DAEMON_PORTS="{ports_env}"\ndaemon_ports {host}'],
                         capture_output=True, text=True, check=True).stdout
    return out.split()


def test_default_port_is_11435_when_unconfigured():
    assert _ports("192.168.1.11", "") == ["11435"]
    assert _ports("192.168.1.11", "192.168.1.12=11436,11437") == ["11435"]


def test_vulcan_uses_the_per_gpu_daemons_in_order():
    assert _ports("192.168.1.12", "192.168.1.12=11436,11437") == ["11436", "11437"]
    assert _ports("192.168.1.12", "10.0.0.5=1 192.168.1.12=11437") == ["11437"]


def test_fleet_env_ships_the_vulcan_ports_and_the_script_has_no_hard_coded_daemon_port():
    env = (FLEET / "fleet.env").read_text()
    assert "FLEET_DAEMON_PORTS" in env and "192.168.1.12=11436,11437" in env
    body = "\n".join(l for l in SYNC.splitlines() if not l.lstrip().startswith("#"))
    assert body.count("11435") == 1          # only the default inside daemon_ports()
    assert "OLLAMA_HOST=127.0.0.1:$DPORT" in SYNC
    assert subprocess.run(["bash", "-n", str(FLEET / "fleet-sync.sh")]).returncode == 0
