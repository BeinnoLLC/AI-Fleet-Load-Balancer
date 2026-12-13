"""Pure weakest-capable policy. Probe cadence is supplied by the caller, not global state."""
import json
import math
import re

DEFAULTS = dict(targets=dict(trivial=40, light=30, standard=20, heavy=10),
                max_temp=83, min_success_rate=.8, max_errors=3,
                context_factor=1.2, context_gb=1.5, max_slots=6,
                reserve_slots_self=1, probe_every=10)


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


def select_device(devices, model, model_size_gb, tier, hint=None, pin=None, cfg=None):
    c = {**DEFAULTS, **(cfg or {})}
    tier = infer_tier(model, model_size_gb, hint, tier)
    light = tier in ('trivial', 'light') and bool(model_size_gb and model_size_gb <= 3)
    target = {**DEFAULTS['targets'], **c['targets']}[tier]
    scored, known, unknown = [], [], []
    for d in devices:
        reserved = d.get('reserved_heavy', 'raider' in d.get('name', '').lower())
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
        elif d.get('circuit', 'closed') != 'closed' or d.get('online') is False:
            why = 'circuit/offline'
        elif d.get('temp') is not None and d['temp'] >= c['max_temp']:
            why = 'hot'
        elif d.get('inflight', 0) >= slots:
            why = 'busy/headroom'
        elif not provisional and (d.get('error_count', 0) >= c['max_errors'] or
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
        rank = (bool(reserved and tier != 'heavy'),
                bool(d.get('secondary') and d.get('active_user')), power_rank(d), d.get('util') or 0, d.get('name', ''))
        if light:
            name = d.get('name', '').lower()
            cafe = d.get('controller') or d.get('cafe') or (d.get('secondary') and name != 'sonic')
            order = (0 if cafe and not d.get('active_user') else
                     {'sonic': 1, 'vulcan-g0': 2, 'vulcan-g1': 3, 'vulcan': 3, 'raider': 5}.get(name, 4))
            rank = (bool(d.get('active_user')), order, power_rank(d), bool(not d.get('model_loaded')), d.get('util') or 0, name)
        scored.append(dict(name=d.get('name'), reason=why or ('UNKNOWN' if unproven else 'capable'), rank=rank, slots=slots))
        if why is None:
            (unknown if unproven else known).append((rank, d))
    if known:
        return min(known, key=lambda x: x[0])[1], 'weakest capable', scored
    sequence = c.get('request_index', 0)
    if unknown and sequence > 0 and sequence % max(10, c['probe_every']) == 0:
        return min(unknown, key=lambda x: x[0])[1], 'UNKNOWN recovery probe', scored
    return None, 'pinned device unavailable' if pin is not None else 'no proven capable device', scored
