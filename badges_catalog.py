"""Fleet badge catalogue: every badge is a rule over facts measured from the events database.

A rule compares one measured fact with a target (op ">=" or "<="). Most rules also name a sample
fact and a minimum, so a badge never rests on one lucky reading. Facts are computed in badges.py
(see FACTS there for what each one counts and where it comes from). Holder types:

    model   a model name (":latest" and "-ctxNk" stripped)
    gpu     one GPU worker (raider, vulcan-g0, vulcan-g1, sonic, medianet1..11)
    device  one machine (raider, vulcan, sonic, medianet1..11, medianet-site)
    fleet   the whole fleet

Hidden badges show as "???" until a holder earns one.
"""
from __future__ import annotations

TIERS = {"bronze": 10, "silver": 25, "gold": 50, "platinum": 100, "legendary": 250}
TIER_ORDER = list(TIERS)

CATEGORIES = {
    "milestone": "Milestones", "accuracy": "Accuracy", "streak": "Streaks", "availability": "Availability",
    "speed": "Speed", "endurance": "Endurance", "reliability": "Reliability", "teamwork": "Teamwork",
    "time": "Night owl & early bird", "thermal": "Cool runner", "green": "Green", "tests": "Diagnostics",
    "surprise": "Surprises",
}

W = ("model", "gpu", "device")          # anything that serves requests
HW = ("gpu", "device")                  # hardware only
F = ("fleet",)

BADGES: list = []


def _b(bid, name, icon, tier, cat, holders, fact, op, target, unit, desc, min_fact=None, min_n=0,
       min_unit="samples", hidden=False):
    BADGES.append({"id": bid, "name": name, "icon": icon, "tier": tier, "category": cat,
                   "holders": list(holders), "hidden": hidden, "desc": desc,
                   "rule": {"fact": fact, "op": op, "target": target, "unit": unit,
                            "min_fact": min_fact, "min": min_n, "min_unit": min_unit}})


# ---------------------------------------------------------------- milestones (completed requests)
for bid, name, icon, tier, n in (
        ("first-light", "First Light", "🌅", "bronze", 1), ("centurion", "Centurion", "💯", "bronze", 100),
        ("kilo", "Kilo Club", "🎖️", "silver", 1000), ("myriad", "Myriad", "🏛️", "gold", 10000),
        ("titan", "Titan", "🗿", "platinum", 25000), ("olympian", "Olympian", "⚡", "legendary", 100000)):
    _b(bid, name, icon, tier, "milestone", W, "ok_all", ">=", n, "completed requests",
       f"Complete {n:,} request{'s' if n > 1 else ''} with a 2xx answer (all time).")
for bid, name, icon, tier, n in (
        ("fleet-10k", "Ten Thousand Voices", "📣", "silver", 10000), ("fleet-50k", "Fifty Grand", "🏟️", "gold", 50000),
        ("fleet-100k", "Hundred Thousand", "🌋", "platinum", 100000),
        ("fleet-250k", "Quarter Million", "🌌", "legendary", 250000)):
    _b(bid, name, icon, tier, "milestone", F, "ok_all", ">=", n, "completed requests",
       f"The whole fleet completes {n:,} requests (all time).")

# ---------------------------------------------------------------- milestones every holder reaches with time and use
# Reachable by a model, a GPU worker, a machine and a Medianet cafe PC alike (W). A quiet PC earns these slowly,
# never by being compared with a busier one. "First" badges need one measured event.
_b("ten-up", "Ten Up", "🔟", "bronze", "milestone", W, "ok_all", ">=", 10, "completed requests",
   "Complete 10 requests with a 2xx answer (all time).")
_b("first-hour", "First Hour", "⏳", "bronze", "milestone", W, "busy_h_all", ">=", 1, "busy hours",
   "One hour of successful generation time in total (parallel requests add up).")
_b("ten-hours", "Ten Hours", "⌛", "silver", "milestone", W, "busy_h_all", ">=", 10, "busy hours",
   "Ten hours of successful generation time in total.")
_b("hundred-hours", "Hundred Hours", "🕰️", "gold", "milestone", W, "busy_h_all", ">=", 100, "busy hours",
   "One hundred hours of successful generation time in total.")
_b("century-days", "Hundred Days", "🗿", "platinum", "milestone", W, "days_active", ">=", 100, "active days",
   "Completed requests on one hundred different days.")
_b("ironclad", "Ironclad", "⛓️", "gold", "milestone", W, "best_streak", ">=", 500, "successes in a row",
   "500 completed requests in a row without a failure (best run ever).")
_b("first-night-job", "First Night Job", "🌃", "bronze", "milestone", W, "night_ok", ">=", 1, "requests 00-05h",
   "A first completed request between midnight and 5 am.")
_b("first-weekend-job", "First Weekend Job", "🎈", "bronze", "milestone", W, "weekend_ok", ">=", 1, "weekend requests",
   "A first completed request on a Saturday or Sunday.")
_b("on-the-grid", "On the Grid", "🔌", "bronze", "milestone", HW, "avail_run_h", ">=", 1, "hours in a row",
   "One measured hour at least 95% available (online, ready, no user). Earned by machines and PCs that report health.")

# ---------------------------------------------------------------- accuracy (success rate, min samples)
_b("steady-hand", "Steady Hand", "🎯", "bronze", "accuracy", W, "acc_all", ">=", 90, "% success",
   "At least 90% success over all time (completed ÷ completed + failed).", "n_all", 50, "counted requests")
_b("sharpshooter", "Sharpshooter", "🏹", "silver", "accuracy", W, "acc_all", ">=", 95, "% success",
   "At least 95% success over all time.", "n_all", 100, "counted requests")
_b("marksman", "Marksman", "🔭", "gold", "accuracy", W, "acc_all", ">=", 99, "% success",
   "At least 99% success over all time.", "n_all", 500, "counted requests")
_b("sniper", "Sniper", "💎", "platinum", "accuracy", W, "acc_all", ">=", 99.9, "% success",
   "At least 99.9% success over all time.", "n_all", 2000, "counted requests")
_b("clean-day", "Clean Day", "🧼", "silver", "accuracy", W, "acc_24h", ">=", 100, "% success",
   "No failed request in the last 24 hours.", "n_24h", 50, "counted requests in 24 h")
_b("flawless-week", "Flawless Week", "✨", "gold", "accuracy", W, "acc_7d", ">=", 100, "% success",
   "No failed request in the last 7 days.", "n_7d", 100, "counted requests in 7 days")
_b("precision-month", "Month of Precision", "📐", "platinum", "accuracy", W, "acc_30d", ">=", 99, "% success",
   "At least 99% success over the last 30 days.", "n_30d", 1000, "counted requests in 30 days")

# ---------------------------------------------------------------- streaks (successes in a row)
for bid, name, icon, tier, n in (
        ("hot-hand", "Hot Hand", "🔥", "bronze", 10), ("on-a-roll", "On a Roll", "🎳", "silver", 50),
        ("unstoppable", "Unstoppable", "🚂", "silver", 100), ("relentless", "Relentless", "🌊", "gold", 250),
        ("juggernaut", "Juggernaut", "🛡️", "platinum", 1000), ("immortal", "Immortal", "♾️", "legendary", 5000)):
    _b(bid, name, icon, tier, "streak", W, "best_streak", ">=", n, "successes in a row",
       f"{n:,} completed requests in a row without a failure (best run ever).")

# ---------------------------------------------------------------- availability (inventory samples, ~10 s)
_b("always-on-day", "Always On", "💡", "silver", "availability", HW, "avail_24h", ">=", 99, "% available",
   "Online, ready and free of a human user in 99% of samples over the last 24 hours (20 measured hours needed).",
   "avail_h_24h", 20, "hours measured in 24 h")
_b("steadfast-week", "Steadfast", "🪨", "gold", "availability", HW, "avail_7d", ">=", 95, "% available",
   "Available in 95% of samples over the last 7 days.", "avail_h_7d", 144, "hours measured in 7 days")
_b("iron-uptime", "Iron Uptime", "🏰", "platinum", "availability", HW, "avail_7d", ">=", 99.5, "% available",
   "Available in 99.5% of samples over the last 7 days.", "avail_h_7d", 144, "hours measured in 7 days")
_b("evergreen", "Evergreen", "🌲", "platinum", "availability", HW, "avail_30d", ">=", 95, "% available",
   "Available in 95% of samples over the last 30 days.", "avail_h_30d", 600, "hours measured in 30 days")
_b("day-shift", "Day Shift", "🌞", "silver", "availability", HW, "avail_run_h", ">=", 24, "hours in a row",
   "24 consecutive hours, each at least 95% available (an hour needs 180 samples).")
_b("week-watch", "Week Watch", "🗓️", "gold", "availability", HW, "avail_run_h", ">=", 168, "hours in a row",
   "7 days in a row, every hour at least 95% available.")
_b("month-vigil", "Month Vigil", "🌙", "legendary", "availability", HW, "avail_run_h", ">=", 720, "hours in a row",
   "30 days in a row, every hour at least 95% available.")

# ---------------------------------------------------------------- speed (model_perf, diagnostics)
for bid, name, icon, tier, n in (
        ("brisk", "Brisk", "🚲", "bronze", 30), ("swift", "Swift", "🏎️", "silver", 60),
        ("rapid", "Rapid", "🚀", "gold", 100), ("hypersonic", "Hypersonic", "☄️", "platinum", 150)):
    _b(bid, name, icon, tier, "speed", W, "tok_s_p50", ">=", n, "tok/s median",
       f"Median measured generation speed of at least {n} tokens per second.", "tok_s_n", 5, "speed readings")
_b("overdrive", "Overdrive", "💨", "gold", "speed", W, "tok_s_max", ">=", 200, "tok/s peak",
   "A measured generation reading of at least 200 tok/s (readings above 1500 are dropped as artefacts).",
   "tok_s_n", 5, "speed readings")
_b("quick-draw", "Quick Draw", "🤠", "silver", "speed", W, "ttft_p50", "<=", 1000, "ms median first token",
   "Median time to first token of 1 second or less.", "ttft_n", 20, "first-token readings")
_b("lightning-reflex", "Lightning Reflex", "⚡", "gold", "speed", W, "ttft_p50", "<=", 300, "ms median first token",
   "Median time to first token of 300 ms or less.", "ttft_n", 20, "first-token readings")
_b("bench-sprinter", "Bench Sprinter", "🏃", "silver", "speed", W, "test_tok_s_best", ">=", 100, "tok/s in a test",
   "A passed diagnostic test generated at 100 tok/s or more.", "tests_passed", 3, "passed tests")
_b("bench-rocket", "Bench Rocket", "🛸", "gold", "speed", W, "test_tok_s_best", ">=", 300, "tok/s in a test",
   "A passed diagnostic test generated at 300 tok/s or more.", "tests_passed", 3, "passed tests")

# ---------------------------------------------------------------- endurance
_b("long-haul", "Long Haul", "🚚", "bronze", "endurance", W, "max_ok_s", ">=", 60, "s generation",
   "One successful generation that ran for at least a minute.")
_b("marathon", "Marathon", "🏃‍♀️", "silver", "endurance", W, "max_ok_s", ">=", 300, "s generation",
   "One successful generation that ran for at least 5 minutes.")
_b("ultramarathon", "Ultramarathon", "🏔️", "gold", "endurance", W, "max_ok_s", ">=", 900, "s generation",
   "One successful generation that ran for at least 15 minutes.")
_b("days-work", "A Day's Work", "🧰", "bronze", "endurance", W, "max_day_busy_h", ">=", 1, "busy hours in a day",
   "One hour of successful generation time within one calendar day.")
_b("overtime", "Overtime", "⏰", "silver", "endurance", W, "max_day_busy_h", ">=", 6, "busy hours in a day",
   "Six hours of successful generation time within one calendar day (parallel requests add up).")
_b("the-grind", "The Grind", "⚙️", "gold", "endurance", W, "max_day_busy_h", ">=", 20, "busy hours in a day",
   "Twenty hours of successful generation time within one calendar day.")
_b("compute-day", "Day of Compute", "🔋", "silver", "endurance", W, "busy_h_all", ">=", 24, "busy hours",
   "24 hours of successful generation time in total.")
_b("compute-week", "Week of Compute", "🏭", "gold", "endurance", W, "busy_h_all", ">=", 168, "busy hours",
   "168 hours (a week) of successful generation time in total.")
_b("compute-month", "Month of Compute", "🌐", "platinum", "endurance", W, "busy_h_all", ">=", 720, "busy hours",
   "720 hours (a month) of successful generation time in total.")
_b("rush-hour", "Rush Hour", "🚦", "silver", "endurance", W, "max_hour_ok", ">=", 100, "requests in one hour",
   "100 completed requests within one clock hour.")
_b("stampede", "Stampede", "🐃", "gold", "endurance", W, "max_hour_ok", ">=", 500, "requests in one hour",
   "500 completed requests within one clock hour.")
_b("big-day", "Big Day", "📈", "gold", "endurance", W, "max_day_ok", ">=", 1000, "requests in one day",
   "1,000 completed requests within one calendar day.")
_b("record-day", "Record Day", "🏆", "platinum", "endurance", W, "max_day_ok", ">=", 5000, "requests in one day",
   "5,000 completed requests within one calendar day.")

# ---------------------------------------------------------------- reliability
_b("no-timeouts", "No Timeouts", "⏱️", "silver", "reliability", W, "timeouts_7d", "<=", 0, "timeouts in 7 days",
   "Not one upstream timeout in the last 7 days.", "n_7d", 50, "counted requests in 7 days")
_b("iron-will", "Iron Will", "🦾", "gold", "reliability", W, "timeouts_30d", "<=", 0, "timeouts in 30 days",
   "Not one upstream timeout in the last 30 days.", "n_30d", 500, "counted requests in 30 days")
_b("comeback-kid", "Comeback Kid", "🔁", "bronze", "reliability", W, "comebacks", ">=", 1, "comebacks",
   "After 3 or more failures in a row, answered 20 requests in a row successfully.")
_b("bounce-back", "Bounce Back", "🏀", "silver", "reliability", W, "comebacks", ">=", 5, "comebacks",
   "Five comebacks: each time 3+ failures in a row, then 20 successes in a row.")

# ---------------------------------------------------------------- teamwork
_b("duet", "Duet", "🎻", "bronze", "teamwork", F, "max_gpus_hour", ">=", 2, "GPUs in one hour",
   "Two GPU workers completed requests within the same clock hour.")
_b("trio", "Trio", "🎺", "silver", "teamwork", F, "max_gpus_hour", ">=", 3, "GPUs in one hour",
   "Three GPU workers completed requests within the same clock hour.")
_b("full-house", "Full House", "🃏", "gold", "teamwork", F, "max_gpus_hour", ">=", 4, "GPUs in one hour",
   "Four GPU workers (every home GPU) completed requests within the same clock hour.")
_b("ensemble", "Ensemble", "🎼", "gold", "teamwork", F, "max_devices_hour", ">=", 4, "machines in one hour",
   "Four machines (the Medianet site counts as one) completed requests within the same clock hour.")
_b("cafe-crew", "Cafe Crew", "☕", "silver", "teamwork", F, "medianet_ready_hour", ">=", 5, "PCs ready in one hour",
   "Five Medianet PCs online, inference-ready and free of a customer for most of the same hour.")
_b("cafe-squad", "Cafe Squad", "🧑‍🤝‍🧑", "gold", "teamwork", F, "medianet_ready_hour", ">=", 10, "PCs ready in one hour",
   "Ten Medianet PCs ready for most of the same hour.")
_b("whole-cafe", "Whole Cafe", "🏪", "platinum", "teamwork", F, "medianet_ready_hour", ">=", 11, "PCs ready in one hour",
   "All eleven Medianet PCs ready for most of the same hour.")
_b("well-travelled", "Well Travelled", "🧳", "bronze", "teamwork", ("model",), "gpus_served", ">=", 2, "GPUs",
   "Completed requests on two different GPU workers.")
_b("globetrotter", "Globetrotter", "🌍", "gold", "teamwork", ("model",), "gpus_served", ">=", 4, "GPUs",
   "Completed requests on four different GPU workers.")
_b("polyglot", "Polyglot", "🗣️", "silver", "teamwork", HW, "models_served", ">=", 5, "models",
   "Completed requests for five different models.")
_b("repertoire", "Repertoire", "🎭", "gold", "teamwork", HW, "models_served", ">=", 10, "models",
   "Completed requests for ten different models.")
_b("buffet", "Buffet", "🍱", "gold", "teamwork", F, "max_models_day", ">=", 10, "models in one day",
   "The fleet completed requests for ten different models within one calendar day.")

# ---------------------------------------------------------------- time of day (local time of the host)
_b("night-owl", "Night Owl", "🦉", "bronze", "time", W, "night_ok", ">=", 10, "requests 00-05h",
   "Ten completed requests between midnight and 5 am.")
_b("vampire", "Vampire", "🧛", "silver", "time", W, "night_ok", ">=", 500, "requests 00-05h",
   "500 completed requests between midnight and 5 am.")
_b("early-bird", "Early Bird", "🐦", "bronze", "time", W, "dawn_ok", ">=", 10, "requests 05-08h",
   "Ten completed requests between 5 and 8 am.")
_b("rooster", "Rooster", "🐓", "silver", "time", W, "dawn_ok", ">=", 200, "requests 05-08h",
   "200 completed requests between 5 and 8 am.")
_b("weekend-warrior", "Weekend Warrior", "🛹", "bronze", "time", W, "weekend_ok", ">=", 100, "weekend requests",
   "100 completed requests on Saturdays and Sundays.")
_b("around-the-clock", "Around the Clock", "🕛", "gold", "time", W, "full_day", ">=", 24, "active hours in a day",
   "Completed at least one request in every one of the 24 hours of a calendar day.")
_b("regular", "Regular", "📅", "silver", "time", W, "days_active", ">=", 7, "active days",
   "Completed requests on seven different days.")
_b("fixture", "Fixture", "📌", "gold", "time", W, "days_active", ">=", 30, "active days",
   "Completed requests on thirty different days.")
_b("week-streak", "Week Streak", "🔗", "silver", "time", W, "day_streak", ">=", 7, "days in a row",
   "Completed requests every day for seven days in a row.")
_b("month-streak", "Month Streak", "⛓️", "platinum", "time", W, "day_streak", ">=", 30, "days in a row",
   "Completed requests every day for thirty days in a row.")

# ---------------------------------------------------------------- thermal (GPU samples at >= 50% utilisation)
_b("cool-runner", "Cool Runner", "🧊", "silver", "thermal", ("gpu",), "temp_loaded_max", "<=", 65, "°C peak under load",
   "Never above 65 °C while at least 50% busy.", "loaded_h", 3, "hours under load")
_b("ice-cold", "Ice Cold", "❄️", "gold", "thermal", ("gpu",), "temp_loaded_max", "<=", 55, "°C peak under load",
   "Never above 55 °C while at least 50% busy.", "loaded_h", 3, "hours under load")
_b("chill-pill", "Chill Pill", "💊", "gold", "thermal", ("gpu",), "temp_loaded_avg", "<=", 50, "°C mean under load",
   "Average temperature of 50 °C or less while at least 50% busy.", "loaded_h", 6, "hours under load")
_b("heavy-lifter", "Heavy Lifter", "🏋️", "silver", "thermal", ("gpu",), "loaded_h", ">=", 24, "hours under load",
   "24 hours in total at 50% utilisation or more (summed share of each measured hour).")
_b("never-sweats", "Never Sweats", "😎", "bronze", "thermal", ("gpu",), "temp_max", "<=", 70, "°C peak",
   "Never above 70 °C in any recorded sample.", "temp_h", 24, "hours measured")

# ---------------------------------------------------------------- green
_b("home-grown", "Home Grown", "🌱", "silver", "green", F, "home_share_7d", ">=", 90, "% on own GPUs",
   "90% of completed requests in the last 7 days served by fleet GPUs instead of the external fallback.",
   "fleet_ok_7d", 100, "completed requests in 7 days")
_b("self-reliant", "Self Reliant", "🍃", "gold", "green", F, "home_share_7d", ">=", 99, "% on own GPUs",
   "99% of completed requests in the last 7 days served by fleet GPUs.", "fleet_ok_7d", 500,
   "completed requests in 7 days")
_b("off-grid", "Off Grid", "🌳", "platinum", "green", F, "home_share_7d", ">=", 99.9, "% on own GPUs",
   "99.9% of completed requests in the last 7 days served by fleet GPUs.", "fleet_ok_7d", 2000,
   "completed requests in 7 days")

# ---------------------------------------------------------------- diagnostics (test_runs)
_b("examined", "Examined", "🩺", "bronze", "tests", W, "tests_passed", ">=", 1, "passed tests",
   "Passed a diagnostic test (an answer with tokens, no error).")
_b("honor-roll", "Honor Roll", "📜", "silver", "tests", W, "tests_passed", ">=", 10, "passed tests",
   "Passed ten diagnostic tests.")
_b("valedictorian", "Valedictorian", "🎓", "gold", "tests", W, "tests_passed", ">=", 50, "passed tests",
   "Passed fifty diagnostic tests.")
_b("straight-as", "Straight A's", "🅰️", "gold", "tests", W, "tests_rate", ">=", 90, "% tests passed",
   "At least 90% of diagnostic tests passed.", "tests_total", 20, "tests run")

# ---------------------------------------------------------------- surprises (hidden until earned)
_b("phoenix", "Phoenix", "🐦‍🔥", "gold", "surprise", W, "max_comeback_fail", ">=", 10, "failures before a comeback",
   "Rose from 10 or more failures in a row to 20 successes in a row.", hidden=True)
_b("hat-trick", "Hat Trick", "🎩", "silver", "surprise", W, "comebacks", ">=", 3, "comebacks",
   "Three comebacks.", hidden=True)
_b("insomniac", "Insomniac", "😵‍💫", "platinum", "surprise", W, "night_ok", ">=", 1000, "requests 00-05h",
   "1,000 completed requests between midnight and 5 am.", hidden=True)
_b("lucky-seven", "Lucky Seven", "🎰", "gold", "surprise", W, "best_streak", ">=", 777, "successes in a row",
   "777 completed requests in a row.", hidden=True)
_b("leet", "Leet", "👾", "silver", "surprise", W, "ok_all", ">=", 1337, "completed requests",
   "1,337 completed requests.", hidden=True)
_b("over-9000", "Over 9000", "📟", "gold", "surprise", W, "ok_all", ">=", 9001, "completed requests",
   "More than 9,000 completed requests.", hidden=True)
_b("the-answer", "The Answer", "🌌", "bronze", "surprise", W, "max_hour_ok", ">=", 42, "requests in one hour",
   "42 completed requests in one clock hour.", hidden=True)
_b("speed-demon", "Speed Demon", "😈", "platinum", "surprise", W, "tok_s_max", ">=", 500, "tok/s peak",
   "A measured generation reading of 500 tok/s or more.", "tok_s_n", 5, "speed readings", hidden=True)
_b("saint-patience", "Patience of a Saint", "😇", "legendary", "surprise", W, "max_ok_s", ">=", 1800, "s generation",
   "One successful generation that ran for 30 minutes.", hidden=True)
_b("polar-bear", "Polar Bear", "🐻‍❄️", "platinum", "surprise", ("gpu",), "temp_loaded_max", "<=", 45,
   "°C peak under load", "Never above 45 °C while at least 50% busy.", "loaded_h", 3, "hours under load",
   hidden=True)
_b("grand-slam", "Grand Slam", "🎾", "legendary", "surprise", F, "max_devices_hour", ">=", 5, "machines in one hour",
   "Five machines completed requests within the same clock hour.", hidden=True)
_b("full-moon", "Full Moon", "🌕", "legendary", "surprise", W, "full_days", ">=", 7, "round-the-clock days",
   "Seven calendar days with a completed request in every hour.", hidden=True)
_b("zero-gravity", "Zero Gravity", "🪐", "legendary", "surprise", W, "ttft_p50", "<=", 100, "ms median first token",
   "Median time to first token of 100 ms or less.", "ttft_n", 50, "first-token readings", hidden=True)
_b("night-and-day", "Night and Day", "☯️", "silver", "surprise", W, "night_dawn_min", ">=", 50,
   "requests at night and at dawn", "At least 50 completed requests between 00-05h and 50 between 05-08h.",
   hidden=True)

# Added after the first release: databases that never recorded a catalogue snapshot treat these as backfill.
ADDED_LATER = frozenset(("ten-up", "first-hour", "ten-hours", "hundred-hours", "century-days", "ironclad",
                         "first-night-job", "first-weekend-job", "on-the-grid"))
# ---------------------------------------------------------------- icons
# Every badge has a real inline SVG glyph (24x24, stroke = currentColor, no emoji, no external asset). The glyph is
# chosen by what the badge measures (GLYPH_BY_FACT) and otherwise by its category. The tier colours the medal around
# it in the dashboard, so one glyph reads the same in light and dark themes.
_G = 'fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"'
GLYPHS = {
    "medal": f'<g {_G}><circle cx="12" cy="14" r="5.5"/><path d="M8.5 9.5 6 3h4l2 4 2-4h4l-2.5 6.5"/></g>',
    "target": f'<g {_G}><circle cx="12" cy="12" r="9"/><circle cx="12" cy="12" r="5"/><circle cx="12" cy="12" r="1.2" fill="currentColor"/></g>',
    "flame": f'<path {_G} d="M12 3c1 4 5 5 5 10a5 5 0 0 1-10 0c0-2 1-3 2-4 0 2 1 3 2 3 0-3-1-5 1-9z"/>',
    "shield": f'<g {_G}><path d="M12 3 4.5 6v5.5c0 4.5 3 8 7.5 9.5 4.5-1.5 7.5-5 7.5-9.5V6z"/><path d="m8.5 12 2.5 2.5 4.5-5"/></g>',
    "bolt": f'<path {_G} d="M13 2 4.5 14H11l-1 8 8.5-12H12z"/>',
    "gauge": f'<g {_G}><path d="M4 18a8.5 8.5 0 1 1 16 0"/><path d="m12 18 4-6"/></g>',
    "wrench": f'<path {_G} d="M14.5 6.5a4 4 0 0 0 4.8 4.8L20 12l-8 8-4-4 8-8zM6 18l-2 2"/>',
    "people": f'<g {_G}><circle cx="9" cy="8" r="3"/><circle cx="17" cy="9" r="2.5"/><path d="M3 20c0-3.5 2.7-6 6-6s6 2.5 6 6M15 14.3c3 .1 5.5 2 6 5.2"/></g>',
    "moon": f'<path {_G} d="M20 14.5A8 8 0 1 1 9.5 4a6.5 6.5 0 0 0 10.5 10.5z"/>',
    "sun": f'<g {_G}><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M2 12h2M20 12h2M5 5l1.5 1.5M17.5 17.5 19 19M19 5l-1.5 1.5M6.5 17.5 5 19"/></g>',
    "snow": f'<path {_G} d="M12 2v20M4 7l16 10M20 7 4 17M9 4l3 2 3-2M9 20l3-2 3 2"/>',
    "leaf": f'<path {_G} d="M5 19C5 10 10 5 20 4c0 10-5 15-14 15zM5 19c3-5 6-8 10-10"/>',
    "flask": f'<path {_G} d="M9 3h6M10 3v6l-5.5 9.5A2 2 0 0 0 6.2 21h11.6a2 2 0 0 0 1.7-2.5L14 9V3M7.5 15h9"/>',
    "star": f'<path {_G} d="m12 3 2.7 5.6 6.1.9-4.4 4.3 1 6.1L12 17l-5.4 2.9 1-6.1-4.4-4.3 6.1-.9z"/>',
    "clock": f'<g {_G}><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></g>',
    "calendar": f'<g {_G}><rect x="3.5" y="5" width="17" height="15" rx="2"/><path d="M8 3v4M16 3v4M3.5 10h17"/></g>',
    "chain": f'<path {_G} d="M10 14a4 4 0 0 0 5.7 0l3-3a4 4 0 0 0-5.7-5.7l-1 1M14 10a4 4 0 0 0-5.7 0l-3 3a4 4 0 0 0 5.7 5.7l1-1"/>',
    "globe": f'<g {_G}><circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3c3 3 3 15 0 18M12 3c-3 3-3 15 0 18"/></g>',
    "heart": f'<path {_G} d="M12 20S4 15 4 9.5A4.5 4.5 0 0 1 12 7a4.5 4.5 0 0 1 8 2.5C20 15 12 20 12 20z"/>',
    "unknown": f'<g {_G}><circle cx="12" cy="12" r="9"/><path d="M9.5 9.5a2.5 2.5 0 1 1 3.5 2.3c-.7.4-1 .9-1 1.7M12 17h.01"/></g>',
}
GLYPH_BY_CATEGORY = {
    "milestone": "medal", "accuracy": "target", "streak": "flame", "availability": "shield", "speed": "bolt",
    "endurance": "gauge", "reliability": "wrench", "teamwork": "people", "time": "clock", "thermal": "snow",
    "green": "leaf", "tests": "flask", "surprise": "star",
}
GLYPH_BY_FACT = {
    "busy_h_all": "clock", "loaded_h": "clock", "days_active": "calendar", "day_streak": "calendar",
    "full_days": "calendar", "full_day": "calendar", "weekend_ok": "calendar", "night_ok": "moon", "dawn_ok": "sun",
    "night_dawn_min": "moon", "best_streak": "chain", "comebacks": "heart", "max_comeback_fail": "heart",
    "home_share_7d": "leaf", "medianet_ready_hour": "people", "models_served": "globe", "gpus_served": "globe",
}
GLYPH_BY_ID = {"fleet-10k": "globe", "fleet-50k": "globe", "fleet-100k": "globe", "fleet-250k": "globe",
               "early-bird": "sun", "rooster": "sun", "phoenix": "heart", "full-moon": "moon"}


def glyph_for(b: dict) -> str:
    return GLYPH_BY_ID.get(b["id"]) or GLYPH_BY_FACT.get(b["rule"]["fact"]) or GLYPH_BY_CATEGORY[b["category"]]


for _bd in BADGES:
    _bd["icon"] = glyph_for(_bd)          # an ASCII glyph key, never an emoji; SVG markup lives in GLYPHS
TIER_NAMES = ("bronze", "silver", "gold", "platinum")   # the four classic tiers; "legendary" is the rare fifth


def _chains() -> dict:
    """Next tier of the same measurement: badges sharing (fact, op), ordered by target. id -> next badge id."""
    groups: dict = {}
    for _bd in BADGES:
        r = _bd["rule"]
        groups.setdefault((r["fact"], r["op"]), []).append(_bd)
    nxt: dict = {}
    for (_f, op), v in groups.items():
        v.sort(key=lambda x: (x["rule"]["target"] if op == ">=" else -x["rule"]["target"], TIERS[x["tier"]]))
        for a, b2 in zip(v, v[1:]):
            if b2["rule"]["target"] != a["rule"]["target"] and set(a["holders"]) & set(b2["holders"]):
                nxt[a["id"]] = b2["id"]
    return nxt


BY_ID = {b["id"]: b for b in BADGES}
NEXT_TIER = _chains()

assert len(BY_ID) == len(BADGES), "duplicate badge id"
