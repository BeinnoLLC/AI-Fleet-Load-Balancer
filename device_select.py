"""Weakest-capable policy with caller-owned round-robin cursors and probe cadence."""
from bisect import bisect_left
import json
import math
import re

DEFAULTS = dict(targets=dict(trivial=40, light=30, standard=20, heavy=10),
                max_temp=83, min_success_rate=.8, max_errors=3,
                context_factor=1.2, context_gb=1.5, max_slots=6,
                reserve_slots_self=1, probe_every=10, band_tolerance=.25,
                band_boundaries=None)


def is_reserved(d):
    """Raider-named hosts keep the heavy-work reserve, except a llama-server (CPU/RAM) instance that merely
    runs on Raider: it has its own slots and is never the reserved GPU."""
    if d.get('backend') == 'llama_server':
        return bool(d.get('reserved_heavy'))
    return bool(d.get('reserved_heavy') or 'raider' in d.get('name', '').lower())


def parse_hint(value):
    try:
        value = json.loads(value) if isinstance(value, str) else value
        if not isinstance(value, dict):
            return {}
        out = {}
        if isinstance(value.get('tier'), str) and value.get('tier') in ('trivial', 'light', 'standard', 'heavy', 'tools'):
            out['tier'] = value['tier']
        for key in ('lang', 'difficulty'):
            if isinstance(value.get(key), str):
                out[key] = value[key][:64]
        if isinstance(value.get('tools'), bool):
            out['tools'] = value['tools']
        if isinstance(value.get('conf'), (int, float)) and 0 <= value['conf'] <= 1:
            out['conf'] = value['conf']
        return out
    except (ValueError, TypeError):
        return {}


def request_hint(payload, header=None):
    """Strip routing metadata even when malformed; header takes precedence."""
    body_hint = payload.pop('hermes_route', None)
    hint = parse_hint(header if header is not None else body_hint)
    if payload.get('tools'):
        hint['tools'] = True
    text = payload.get('prompt', '')
    messages = payload.get('messages')
    if isinstance(messages, list):
        text = next((m.get('content', '') for m in reversed(messages)
                     if isinstance(m, dict) and m.get('role') == 'user'), text)
    if isinstance(text, str) and re.search(r'\breviews?\b', text, re.IGNORECASE):
        hint['difficulty'] = 'review'
    return hint


def infer_tier(model, size, hint=None, tier=None):
    hint = parse_hint(hint)
    if (hint.get('tools') or hint.get('tier') in ('heavy', 'tools')
            or hint.get('difficulty') in ('review', 'reviews', 'heavy')
            or 'glm-4.7-flash' in (model or '').lower() or (size or 0) > 8):
        return 'heavy'
    return hint.get('tier') or (tier if tier in DEFAULTS['targets'] else
                              ('light' if size and size <= 3 else 'standard' if size and size <= 5 else 'heavy'))


def slots_for(device, size, cfg=None):
    c = {**DEFAULTS, **(cfg or {})}
    if device.get('slots') is not None:
        return max(0, int(device['slots']))
    if not size or size <= 0:
        return 1
    return max(1, min(c['max_slots'], math.floor(
        (device.get('vram_total_mb', 0) / 1024 - c['context_gb']) / (size * c['context_factor']))))


def power_rank(device):
    if device.get('power_rank') is not None:
        return device['power_rank']
    name = (device.get('gpu_name') or device.get('name') or '').lower()
    for gpu, rank in [('4090', 100), ('4080', 80), ('3090', 65), ('3080', 55), ('4070', 50), ('3070', 40), ('4060', 35), ('3060', 30)]:
        if gpu in name:
            return rank
    return min(99, device.get('vram_total_mb', 0) / 1024 + (device.get('tok_s') or 0) / 10)


def capability_bands(devices, tier, cfg):
    """Band the full inventory, so busy devices do not shift boundaries.

    Default bands span [weakest rank, weakest rank * (1 + tolerance)].
    Explicit boundaries are inclusive upper power-rank limits.
    """
    bands, anchors = {}, {}
    boundaries = cfg.get('band_boundaries')
    for d in sorted(devices, key=power_rank):
        reserved = bool(tier != 'heavy' and is_reserved(d))
        rank = power_rank(d)
        if boundaries is not None:
            band = bisect_left(sorted(boundaries), rank)
        else:
            if reserved not in anchors or rank > anchors[reserved] * (1 + cfg['band_tolerance']):
                anchors[reserved] = rank
            band = anchors[reserved]
        bands[d['url']] = (reserved, band)
    return bands


def round_robin(candidates, bands, model, cursors):
    band = min(bands[d['url']] for d, slots in candidates)
    entries = []
    for d, slots in candidates:
        if bands[d['url']] == band:
            # A normal host is one peer; a controller represents free PCs.
            weight = slots - d.get('inflight', 0) if d.get('controller') else 1
            for slot in range(weight):
                entries.append(((d.get('name', ''), d['url'], slot), d))
    entries.sort(key=lambda entry: entry[0])
    key = (model, band)
    previous = cursors.get(key)
    if previous is None:
        entry = min(entries, key=lambda entry: (entry[1].get('inflight', 0), entry[0]))
    else:
        entry = next((entry for entry in entries if entry[0] > previous), entries[0])
    cursors[key] = entry[0]
    return entry[1]


def select_device(devices, model, model_size_gb, tier, hint=None, pin=None, cfg=None, cursors=None):
    c = {**DEFAULTS, **(cfg or {})}
    tier = infer_tier(model, model_size_gb, hint, tier)
    light = tier in ('trivial', 'light') and bool(model_size_gb and model_size_gb <= 3)
    target = {**DEFAULTS['targets'], **c['targets']}[tier]
    bands = capability_bands(devices, tier, c)
    cursors = cursors if cursors is not None else {}
    scored, known, unknown = [], [], []
    for d in devices:
        reserved = is_reserved(d)
        slots = slots_for(d, model_size_gb, c)
        if reserved and tier != 'heavy':
            slots = max(0, slots - c['reserve_slots_self'])
        provisional = (light and d.get('success_count_24h', 0) >= 1
                       and d.get('error_count_15m') == 0)
        why = None
        if pin is not None and pin not in (d.get('name'), d.get('url')):
            why = 'not pinned device'
        elif d.get('yielded') or d.get('leased'):
            why = 'yielded'
        elif d.get('excluded'):
            why = 'excluded'
        elif d.get('circuit', 'closed') != 'closed':
            why = d['circuit']
        elif d.get('online') is False:
            why = 'offline'
        elif d.get('temp') is not None and d['temp'] >= c['max_temp']:
            why = 'hot'
        elif d.get('active_user'):
            why = 'active user'
        elif d.get('inflight', 0) >= slots:
            why = f"full {d.get('inflight', 0)}/{slots}"
        elif (d.get('error_count', 0) >= c['max_errors'] or
              (d.get('success_rate') is not None and d['success_rate'] < c['min_success_rate'])):
            why = 'failing'
        elif (not (provisional and d.get('speed_samples', 0) < 3)
              and d.get('tok_s') is not None and d['tok_s'] < target):
            why = 'slow'
        elif not d.get('has_model') and not (model_size_gb and
                d.get('vram_free_mb', 0) >= (model_size_gb * c['context_factor'] + c['context_gb']) * 1024):
            why = 'does not fit'
        unproven = not provisional and (d.get('success_rate') is None or d.get('tok_s') is None
                    or d.get('temp') is None or d.get('health') == 'UNKNOWN')
        rank = bands[d['url']]
        scored.append(dict(name=d.get('name'), reason=why or ('UNKNOWN' if unproven else 'capable'), rank=rank, slots=slots))
        if why is None:
            (unknown if unproven else known).append((d, slots))
    sequence = c.get('request_index', 0)
    # A llama-server host (CPU/RAM, slow) is tried only when no GPU host can take the request.
    slow = lambda entry: entry[0].get('backend') == 'llama_server'
    for pool in (False, True):
        pk = [e for e in known if slow(e) == pool]
        pu = [e for e in unknown if slow(e) == pool]
        # Reserved devices remain last resort even when they have proven history.
        for reserved in (False, True):
            proven = [entry for entry in pk if bands[entry[0]['url']][0] == reserved]
            fresh = [entry for entry in pu if bands[entry[0]['url']][0] == reserved]
            if proven and fresh and sequence > 0 and sequence % max(1, c['probe_every']) == 0:
                return round_robin(fresh, bands, model, cursors), 'UNKNOWN recovery probe', scored
            if proven:
                return round_robin(proven, bands, model, cursors), 'weakest capable', scored
            if fresh:
                return round_robin(fresh, bands, model, cursors), 'UNKNOWN fallback', scored
    reason = 'pinned device unavailable' if pin is not None else 'no capable device available'
    reasons = ', '.join(f"{d['name']}:{d['reason']}" for d in scored)
    return None, f"{reason}; {reasons or 'no devices'}", scored
