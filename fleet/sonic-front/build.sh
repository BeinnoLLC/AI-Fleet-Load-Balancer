#!/usr/bin/env bash
# build.sh - snapshot Raider's live v2 front into pkg/ and hazem-ollama-front.tgz
set -euo pipefail
S="$(cd "$(dirname "$0")" && pwd)"; R="$(cd "$S/../.." && pwd)"; P="$S/pkg"
rm -rf "$P.old"; [ -d "$P" ] && mv "$P" "$P.old"
mkdir -p "$P/app" "$P/wheels"
cp "$S"/src/{run.sh,front.env,install.sh,uninstall.sh} "$P/"; chmod +x "$P"/*.sh
for f in "$R"/*.py; do case "$(basename "$f")" in demo_*|test_*) continue;; esac; cp "$f" "$P/app/"; done
echo '[]' > "$P/app/fleet_hosts.json"
# never ship secrets
if grep -l -E 'hft-[A-Za-z0-9]{16,}|BEGIN [A-Z ]*PRIVATE KEY' "$P"/app/* >/dev/null 2>&1; then echo "build: secret-like string in payload - abort"; exit 4; fi
"$R/.venv/bin/python" - "$P" > "$P/requirements.txt" <<'PY'
import ast,sys,pathlib,importlib.metadata as md
p=pathlib.Path(sys.argv[1])/"app"; local={f.stem for f in p.glob("*.py")}; mods=set()
for f in p.glob("*.py"):
    try: t=ast.parse(f.read_text())
    except Exception: continue
    for n in ast.walk(t):
        if isinstance(n,ast.Import): mods|={a.name.split(".")[0] for a in n.names}
        elif isinstance(n,ast.ImportFrom) and n.module and not n.level: mods.add(n.module.split(".")[0])
pd=md.packages_distributions(); out=set()
for m in mods-local-set(sys.stdlib_module_names):
    for d in pd.get(m,[]): out.add(f"{d}=={md.version(d)}")
print("\n".join(sorted(out)))
PY
PIP="$R/.venv/bin/python -m pip"
$PIP -q download -d "$P/wheels" pip >/dev/null 2>&1 || true
for v in 3.10 3.11 3.12 3.13 3.14; do
  $PIP -q download -d "$P/wheels" --only-binary=:all: --platform manylinux2014_x86_64 --platform manylinux_2_17_x86_64 --python-version $v -r "$P/requirements.txt" >/dev/null 2>&1 || echo "build: wheel download for py$v incomplete (install.sh falls back to online pip)"
done
( cd "$P" && tar czf "$S/hazem-ollama-front.tgz" . )
echo "build: $(ls "$P/app" | wc -l) app files, $(ls "$P/wheels" | wc -l) wheels, tgz $(du -h "$S/hazem-ollama-front.tgz" | cut -f1)"
