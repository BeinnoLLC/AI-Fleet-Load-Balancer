#!/usr/bin/env python3
"""Check the real staging diagnostic and its durable latest result."""
import json
import sys
import time
import urllib.request


def main():
    base, phase = sys.argv[1:]
    if phase not in ('run', 'read'):
        raise SystemExit('Usage: persist_check.py BASE_URL run|read')
    def request(path, body=None, timeout=150):
        req = urllib.request.Request(base.rstrip('/') + path,
            data=json.dumps(body).encode() if body is not None else None,
            headers={'Content-Type': 'application/json'})
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return json.load(response)
    row = None
    try:
        started = time.time()
        if phase == 'run':
            request('/gpu/test', {'device': 'server:sonic', 'controller': None,
                    'model': 'llama3.2:3b', 'timeout_s': 120, 'manual': True, 'preset': 'ping'})
        while True:
            rows = request('/gpu/tests/latest', timeout=10).get('results', [])
            row = next((r for r in rows if (r.get('device_id') or r.get('selected', {}).get('device')) == 'server:sonic'
                        and r.get('model') == 'llama3.2:3b'), None)
            if phase == 'read' or (row and row.get('finished_at', 0) >= started) or time.time()-started >= 150:
                break
            time.sleep(1)
        ok = bool(row and row.get('finished_at') and (phase == 'read' or row['finished_at'] >= started))
    except Exception:
        ok = False
    # Only public result metadata, never prompts, transport URLs or credentials.
    public = {key: row.get(key) for key in ('run_id', 'device_id', 'model', 'preset', 'status', 'latency_ms', 'finished_at', 'finished_at_iso')} if row else None
    print(json.dumps({'phase': phase, 'row': public, 'ok': ok}))
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())
