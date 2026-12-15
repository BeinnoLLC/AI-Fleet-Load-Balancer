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
BY_ID = {b["id"]: b for b in BADGES}
assert len(BY_ID) == len(BADGES), "duplicate badge id"
