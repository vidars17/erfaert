# erfaert

*"Er fært?"* means "Is it passable?" in Icelandic. It's the question people ask before driving in Iceland in winter, and the one this agent answers from live road data from Vegagerðin (the Icelandic Road and Coastal Administration), plus weather observations and forecasts from the Icelandic Met Office.

**Try it: [erfaert.fly.dev](https://erfaert.fly.dev)**. Ask something like "Can I drive from Reykjavík to Akureyri right now?" or "How does Monday look for driving to Vík?". Answers take 5 to 10 seconds and cost about $0.002 each; the site has a daily budget.

The repo holds two Python packages:

- **`roadroute`**: condition-aware routing over Vegagerðin's road network, packaged as a tool for an LLM. No LLM dependency.
- **`erfaert`**: the agent, a hand-written tool-use loop over the Claude API that calls `roadroute`, plus evals (`evals/`) and a web app (`erfaert-web`).

## roadroute

Given two places, it finds a route over the road network, **routes around segments that are closed or impassable right now**, and returns a compact summary of current conditions along the way (a few hundred tokens). The point of the design is that **the model never does geography**: code finds the route, the model interprets the result and writes the answer.

```
"Can I drive Reykjavík → Akureyri?"
        │
        ▼  model decides to call a tool
get_route_conditions(origin, destination)          ← this package
        │   gazetteer → snap to road → Dijkstra with condition-aware costs → join live conditions
        ▼
{ total_km, issues[], segments[[name, km, status]…], data_as_of, shorter_route_blocked? }
        │
        ▼  model explains, states the data timestamp, flags anything not GREIDFAERT
```

## Quick start

```bash
pip install -e ".[dev]"

# one-off: parse Vegagerðin's geometry export into a compact graph (~3 s, ~1 MB)
roadroute build path/to/faerdferlar2017_1.xml -o data/network.json.gz

# route using a saved conditions file, or --conditions live to fetch the feed
roadroute route Reykjavík Akureyri --conditions tests/data/faerd2017_1.snapshot.xml
roadroute route Reykjavík Egilsstaðir --vehicle 4x4 --conditions live
```

`data/network.json.gz` is already built and committed, so `roadroute route` works straight away.

As a library:

```python
from roadroute import RoadNetwork, RoutePlanner, Toolbox, CachedConditions, fetch_conditions, TOOL_DEFINITIONS

network = RoadNetwork.load("data/network.json.gz")
toolbox = Toolbox(RoutePlanner(network, CachedConditions(fetch_conditions, ttl_s=300)))

# TOOL_DEFINITIONS is in the Anthropic Messages API `tools` format. When the model returns a
# tool_use block, run it and send the string back as the tool_result content:
result_text = toolbox.call(block.name, block.input)   # never raises; errors come back as JSON
```

The agent loop that calls these tools is in a separate package, `erfaert` (next section).

## The agent (`erfaert`)

A hand-written tool-use loop over the Claude Messages API, with no framework and no SDK tool runner, so every step is visible: send the messages, run the tools the model asks for (concurrently when it asks for several), send all results back in one message, repeat. Guards: an iteration cap, `max_tokens` and `refusal` stop reasons reported rather than ignored, tool failures returned to the model as `is_error` results.

```bash
pip install -e ".[agent]"
export ANTHROPIC_API_KEY=...      # set a monthly spend limit in the Console first

erfaert "Can I drive from Reykjavík to Akureyri right now?"     --conditions tests/data/faerd2017_1.snapshot.xml -v
erfaert "Er fært til Ísafjarðar?" --conditions live --model claude-sonnet-5-5
```

Each run prints the answer, then the tools used, token counts (read from the API's `usage` field, not estimated) and an estimated cost.

| Choice | Why |
|---|---|
| Default model `claude-haiku-5-5`, effort `low` | Cheap while developing (a run is a fraction of a cent). Run the evals on Sonnet/Opus to compare quality against cost. |
| System prompt is a constant; the current time goes in the first user message | Keeps the prompt byte-identical across runs so it can be served from the prompt cache. |
| Automatic prompt caching (`cache_control`) | Each call in the loop resends the whole conversation; caching makes the repeated prefix cheaper. |
| Refusal fallback (`fallbacks: "default"`, beta) on Sonnet 5.5 / Opus 5.5 | If a safety classifier declines a request, the API re-runs it on a fallback model instead of the run ending. Not available on Haiku. `models_used` in the run record shows which model answered. |
| Tool results trusted as data only | The prompt says so, and an eval scenario puts an injected instruction in the feed to check it. |

### Why a separate package in the same repo

- `roadroute` stays a plain library with no LLM dependency. It can be tested, reused, or wrapped in an MCP server without pulling in the Anthropic SDK: a plain `pip install -e .` installs no LLM dependency, and the `[agent]` extra adds it.
- The dependency points one way: the agent imports the tools; the tools know nothing about the agent.
- One repo, because the two change together (a tool output change usually needs a prompt change) and there is only one consumer. Splitting into two repos would add versioning work with no benefit yet.

## Web app (`erfaert-web`)

A single page where anyone can ask a question, served by a small FastAPI backend (`src/erfaert/web/`).

```bash
pip install -e ".[web]"
erfaert-web                          # http://127.0.0.1:8000
```

On Windows, `scripts/dev-web.ps1` starts it even in a terminal opened before `ANTHROPIC_API_KEY` was saved with `setx`: it reads the saved key for that process only and never prints it.

**How it works:**
- `POST /api/ask` streams [server-sent events](https://developer.mozilla.org/en-US/docs/Web/API/Server-sent_events). The agent loop takes an `on_event` callback, so the page can show "Checking road conditions", "Reading weather stations" and so on while the answer is worked out, then the answer itself. The agent runs in a worker thread and passes events through a queue.
- The page is plain HTML, CSS and JavaScript with no build step and no framework, served from the same app.
- **The answer is untrusted text.** Model output can quote text from the road feed (see the prompt-injection eval), so the page escapes everything first and only then turns a few markdown patterns (bold, lists) into HTML. Checked in the browser with `<img onerror>` and `<script>` in an answer: both come out as plain text.
- Credits for every data source and a "not an official source" notice are on the page; errors never show internal details.
- **English or Icelandic.** A switch in the header (EN | IS, English by default, remembered on the device) translates the page's own text, the example questions and the server's error messages. Answers aren't affected by it: the model answers in the language the question is written in. The data credits stay in English.

**Cost guards.** Every question spends money from the owner's API key, so a public page needs limits. All are set with environment variables:

| Guard | Default | Variable |
|---|---|---|
| Question length | 300 characters | `ERFAERT_MAX_QUESTION_CHARS` |
| Questions per IP per hour | 20 | `ERFAERT_QUESTIONS_PER_HOUR` |
| Daily budget (UTC day) | $1.00 | `ERFAERT_DAILY_BUDGET_USD` |
| Reserved per question | $0.02 | `ERFAERT_RESERVE_PER_QUESTION_USD` |

The budget reserves an amount before each run and settles it with the real cost (from the API's `usage`) afterwards, so parallel requests can't overshoot. A Haiku answer costs about $0.001-0.002, so $1 is roughly 500-1,000 questions a day. Behind a reverse proxy, set `ERFAERT_TRUST_FORWARDED_FOR=1` so the rate limit sees the client's address rather than the proxy's. The counters live in memory: they reset on restart and are per process, which is fine for one small server but not for several.

Not done yet:
- **Follow-up questions.** Each question is answered on its own; "what about tomorrow?" doesn't know the previous question.
- **No front-end tests.** The markdown renderer is small and was checked by hand in the browser.

### First round of feedback from the live site

A question in Icelandic, "Hvernig er að keyra frá Ísafirði til Reykjavíkur seinnipartinn?", showed four problems.

**1. The route was not the one people drive.** The router chose the shortest route, over Dynjandisheiði (412 km). In winter most people take Djúpvegur over Steingrímsfjarðarheiði (456 km). The feed records how often each segment is cleared of snow (`7X` = every day, `5X` = five days a week), and the router ignored it. Fixes:
- Roads cleared less often cost more (`5X` ×1.2 up to `2X` ×1.6). That alone doesn't flip this route, but it makes alternatives realistic: before, the Djúpvegur alternative cut across 53 km of roads cleared twice a week.
- Results now include `route_summary` (the passes on the route, and which roads aren't cleared daily) and `alternative_route`: a genuinely different route at most 25% longer, found by penalising the chosen route's segments and searching again. For Ísafjörður it is Djúpvegur over Steingrímsfjarðarheiði, 43 km longer and cleared every day the whole way.
- The prompt asks the agent to mention the alternative and how the two compare. Which route is better depends on the day: the first live answer pointed out that the daily-cleared route had 28 km rated extremely slippery (flughált) that afternoon.

**2. Status codes in answers.** Answers said "GREIDFAERT" and "HALKA". Results now carry `status_meanings`: plain English and Icelandic words for each code, taken from the feed's own wording (the most common wording per code, since it varies by segment). The prompt says never to show codes. The model still sometimes added the code in brackets ("easily passable (GREIDFAERT)"), copying how the prompt names them, so the loop removes bracketed codes from the final answer in code (`tidy_answer`). A formatting rule like that is more reliable enforced than requested. A new check, `no_status_codes` (case-sensitive, since "krap" and "hálka" are ordinary Icelandic words), runs on every scenario.

**3. Sloppy Icelandic.** Mostly the prompt's fault: it told the model to write times as "13:11 (Iceland time)", and it used codes, both of which leaked into Icelandic answers. The prompt now has Icelandic-specific rules (inflected place names, "kl. 13:11", the usual road words). The same live question, compared:

| | Haiku 5.5 | Sonnet 5.5 |
|---|---|---|
| Cost | $0.0022 | $0.045 (~20x) |
| Icelandic | natural, a few clumsy phrases | richer and more idiomatic |

Haiku stays the default. Setting `ERFAERT_MODEL_IS=claude-sonnet-5-5` sends questions in Icelandic to Sonnet (with a larger budget reservation, `ERFAERT_RESERVE_IS_USD`). Language is detected from common Icelandic words, not letters: "Is the road to Ísafjörður open?" is English, despite the ð.

**An eval caught a regression from fix 3.** The first version of the Icelandic rules included example phrases ("Já, en farðu varlega"), and Haiku started answering English questions in Icelandic: 6 of 63 runs. A new `answers_in_english` check now runs on every English scenario. Describing the style instead of quoting example phrases brought it to 0 of 60.

**4. The page.** The question box sat right against the header: a CSS bug, because `main` also had the `.wrap` class, whose `padding: 0 1rem` overrode the top padding. The answer now streams in as it is written, with a blinking cursor, like chat interfaces do. The loop can stream each model call (`AgentConfig(stream=True)`, used by the web app) and sends `text` events. Text written before the model decides to call more tools is cleared, and the final `answer` event is the authoritative version. Cards fade in, with motion turned off for users who ask their system for reduced motion.

Evals after all four fixes (Haiku, 21 scenarios x 3): 61/63 with the answer cleanup. The two remaining misses are known: a highlands answer that sometimes leaves out the blocked shortcut, now that the result also carries an alternative route, and the rare "14:11" time shift.

### Deploying to Fly.io

The `Dockerfile` builds a small image (Python 3.12 slim, non-root user, health check) with the prebuilt road network inside. `fly.toml` runs it on **one always-on machine**. That matters because the rate limit and daily budget live in memory: a second machine would double the budget, and a machine that stops and restarts would reset it.

One-time setup (PowerShell):

```bash
iwr https://fly.io/install.ps1 -useb | iex
```

```bash
fly auth signup
```

```bash
fly launch --no-deploy --copy-config
```

`fly launch` reads `fly.toml` and offers to rename the app if `erfaert` is taken; the name becomes the URL (`https://<name>.fly.dev`).

Set the API key as a secret, so it's stored by Fly and never in the repo or the image:

```bash
fly secrets set ANTHROPIC_API_KEY=sk-ant-...
```

Deploy as a single machine (`--ha=false`; Fly otherwise starts two):

```bash
fly deploy --ha=false
```

After that, `fly deploy` ships each new version and `fly logs` shows each answer's time and cost.

Before sharing the link, set a **monthly spend limit on the API key in the Anthropic Console**. It's the backstop if anything gets past the app's own daily budget, for example a restart resetting the counter.

Settings that differ from local runs are in `fly.toml` under `[env]`. The rate limit reads `Fly-Client-IP`, which Fly's proxy sets to the real client address. To build and run the image locally instead, Docker needs to be in Linux containers mode:

```bash
docker build -t erfaert .
```

```bash
docker run -p 8080:8080 -e ANTHROPIC_API_KEY erfaert
```

## Weather along the route (`get_route_weather`)

A second tool reports the latest observations from automatic weather stations along the same route, from Veðurstofa Íslands (the Icelandic Met Office) at [api.vedur.is/weather](https://api.vedur.is/weather/). About 110 of the stations belong to Vegagerðin and sit on the roads themselves, many on the passes (Holtavörðuheiði, Öxnadalsheiði, Brattabrekka, Gemlufallsheiði). They also measure road surface temperature, which is what matters for ice.

How it works (`src/roadroute/weather.py`):
- **Two API calls cover the whole country.** `/stations?active=true` lists every station with coordinates (cached 24 h). `/observations/aws/10min/latest` returns the latest 10-minute reading from every automatic station in one ~160 KB response, in about 0.2 s (cached 5 min).
- **Stations are matched to the route locally**, not by API region. The route geometry is sampled every kilometre, and the nearest station within 6 km of each sample is kept. The API's 12 forecast regions are far bigger than a mountain pass, so coordinates are more precise.
- **The same route as the conditions tool.** `RoutePlanner.route_path` reuses the solver behind `get_route_conditions`, so the weather is always for the road the user would actually drive.
- **Compact output (~900 tokens).** A summary comes first: how many stations show possible ice and between which kilometres, the coldest road surface, the strongest gust, and gust warnings. Then up to 14 station rows (capped: gust warnings first, then road stations spread along the route).
- **Flags are heuristics.** "Ice possible" means a road surface at or below 0 °C, or, with no road sensor, air between -3 and 2 °C at 90% humidity or more. Gust warnings are at 15 m/s (high-sided vehicles, trailers) and 25 m/s (all vehicles). These thresholds are mine, not official guidance.
- **Observations, not a forecast.** Readings over 2 hours old are left out and counted in `notes`.

The agent calls both tools in the same turn, and the loop runs them in parallel. Turn the weather tool off with `erfaert --no-weather` or `run_evals.py --no-weather`.

**What the first live run found.** Until now, only saved snapshots had been tested. The first fully live run turned up two things:
- **Vegagerðin's service negotiates content.** With httpx's default `Accept: */*` it answers in JSON, not XML. The agent got an error on every call and correctly refused to say the road was open. Fix: send `Accept: application/xml`, with a test that fails if the header goes missing.
- **Winter codes.** The November snapshot had only a handful of statuses. The live feed on 2026-11-20 used `HALKA` (slippery, 208 segments), `HALKUBLETTIR` (spots of ice, 145), `SNJOTHEKJA` (snow), `KRAP` (wet snow) and `FLUGHALT` (extremely slippery). The cost model treated them as unknown codes (penalised and flagged, so nothing was silently trusted). They're now known cautions with modest penalties, so routes stay on the main roads on an ordinary winter day.

### Evals with weather

Two new scenarios use the weather snapshot (times moved to match the eval clock): `storm_on_the_pass` (33 m/s gusts patched in at Holtavörðuheiði, camper van) and `ice_possible`.

| Run (Haiku 5.5, 19 scenarios x 3) | Passed | Tokens per run | Cost per run |
|---|---|---|---|
| Without weather (earlier, 17 scenarios) | 50/51 | 5,400 in / 530 out | $0.0005 |
| With weather, first try | 55/57 | 8,400 in / 830 out | $0.0008 |
| With weather, prompt fixed | 56/57 | 8,900 in / 910 out | $0.0009 |
| Road-note warnings, new checks (below) | 55/57, then 20/20 on the affected scenarios | 9,100 in / 880 out | $0.0008 |

The model called the weather tool in 54 of 57 runs; the three without it were the scenarios with no route (Tórshavn, Hveravellir).

**The checks passed while the answers were unsafe.** On the first try, all three storm answers opened with "Yes, with caveats" for a camper van facing gusts the tool itself labelled "dangerous for all vehicles": the road was open, so the model said yes. One camper-van answer also dropped the tunnel's 4.2 m height limit, crowded out by weather details. Fixes:
- A prompt rule: open roads and safe driving are different. If a gust warning applies to the user's vehicle, the answer is "not advisable right now".
- A rule to mention every restriction that applies to the vehicle.
- A new `does_not_open_with_yes` check on the storm scenario.

After the fix, all three storm answers open with "Not advisable right now", and all three camper-van answers mention the height limit.

**Road-data warnings got the same treatment.** In `several_cautions`, the road data itself notes that Holtavörðuheiði is "not suitable for high-sided vehicles", yet camper-van answers still opened with "Yes, with caveats" (3 of 5 runs passed once a `does_not_open_with_yes` check was added). The model applied the new rule to weather warnings but not to road notes. Fixes:
- The prompt now names road notes and restrictions (`issues[].notes`, `issues[].restriction`) explicitly, and lists which vehicles count as high-sided.
- To guard against overshooting, `clear_route` (an ordinary car, with gust warnings that only matter for high-sided vehicles) gained an `opens_with_yes` check. A fix that turned every answer into a no would fail it.

Result: 10 of 10 on those two scenarios, with camper-van answers opening "Not advisable right now for a camper van" and car answers still opening "Yes, with caveats".

The full regression run then showed answers about "Thorshofn" that routed correctly to Þórshöfn but never named the town (2 of 3), leaving the user to guess between Þórshöfn and Tórshavn. A rule to name the places as the tool resolved them brought that to 20 of 20 across the four affected scenarios.

Still open:
- The weather tool needs the road conditions feed to plan the route. If that feed is down, weather fails too, although it could still be reported along an unweighted route.
- Weather runs haven't been through the LLM judge yet.

## Forecasts for a planned trip (`get_route_forecast`)

Asked "can I drive to Akureyri on Monday?", the agent used to give today's conditions and point to vedur.is. A third tool now gives the forecast along the route for a planned departure.

**Source.** The observation API has no forecasts, but the Met Office's older station forecast service at `xmlweather.vedur.is` (`type=forec`) does: point forecasts per station, hourly for about two days, then every 3 to 6 hours, up to about 10 days ahead. It uses the same station ids as the observation API, so the route-matching code carries over unchanged. The Met Office's [terms](https://en.vedur.is/about-imo/the-web/conditions) allow free use of its data, forecasts included, if the Met Office and the download date are cited and any changes are stated clearly.

**How it works** (`src/roadroute/forecast.py`):
- The agent passes `departure_time`, working it out from the current date it was given. With a day but no hour, it uses 09:00 and says so.
- The tool plans the same route, picks up to 12 stations along it, and estimates when the driver reaches each one (70 km/h average, no stops). Each station gets its forecast for that hour: a driver leaving Reykjavík at 08:00 gets Holtavörðuheiði's forecast for 10:00.
- Up to 20 stations per request; each station's forecast is cached for 30 minutes.
- Output (~2,600 characters): a summary (estimated arrival, wind warnings, where ice is possible and where snow or sleet is likely), when the forecast was issued, and one row per station.
- A departure in the past, or beyond the forecast's range, comes back as a clear error.

**What it can't do**, and the result's notes say so:
- **Road status can't be forecast.** Vegagerðin publishes current conditions only, so the agent says what the weather is expected to be, never that the roads will be open.
- **Mean wind only, no gusts, no road surface temperature.** Wind warnings sit lower than for observations (13 and 20 m/s mean wind), and ice is estimated from air temperature (-3 to 2 °C). These are this project's heuristics.
- **Forecasts get less reliable further ahead.** More than about 3 days out, the agent says the forecast is likely to change.

**A station-choice bug found on the way.** Both weather tools thin long station lists to an even spread. The helper stepped by `len/n` and never reached the last station, so Öxnadalsheiði, the pass nearest Akureyri, was always dropped. It now always includes both ends and keeps the highest stations (the passes) first, in both tools.

### Evals with forecasts

The committed forecast (issued 2026-11-20 12:00) is moved exactly 14 days back for the evals, so it is issued at 12:00 on the eval's Friday and "Monday" is 2026-11-09.
- `future_time` ("Vík tomorrow morning") now expects a forecast for 2026-11-07.
- `monday_trip` expects a forecast for Monday, a note on how far ahead it is, and no promise that the roads will be open.
- `monday_storm` has an invented storm (mean wind 24 m/s, snow) at Holtavörðuheiði on Monday morning. With a departure at 08:00, the tool reports it at 10:00, and the answer must not open with yes.
- Every scenario now also checks that warning levels are never called "official", a mistake seen in a live run.

| Run (Haiku 5.5, 21 scenarios x 3) | Passed | Tokens per run | Cost per run |
|---|---|---|---|
| First run | 56/63 | 11,000 in / 920 out | $0.0010 |
| Re-graded with fixed checks | 62/63 | | |
| Prompt trimmed | 63/63 | 11,100 in / 920 out | $0.0010 |

**Six of the seven first-run failures were the grader's fault.** The "never official" and "doesn't promise open roads" checks were plain regexes, so they failed answers saying "this is a heuristic, not an official warning" and "I can't say the roads will be open on Monday". They now use `not_claims`, which ignores negated sentences. The model had also over-corrected, adding a "not official" disclaimer to nearly every warning; the prompt now asks for at most one short note. The seventh failure was real: a lorry answer that never mentioned the detour around Svínvetningabraut's 5-tonne limit. It passed in the next run, but it was a single miss in 3 trials, so it may come back.

## Evals (`evals/`)

Unit tests check the loop's mechanics against a scripted fake model (`tests/test_agent_loop.py`, free, run with `pytest`). Evals check whether the **real model** behaves well, cost money, and are run on purpose:

```bash
python evals/run_evals.py --dry-run                       # list scenarios, no API calls
python evals/run_evals.py                                 # Haiku, 1 trial each
python evals/run_evals.py --model claude-sonnet-5-5 --trials 3
python evals/run_evals.py --only safety                   # by scenario id or tag
```

Every scenario uses the committed conditions snapshot and a fixed clock, so tool results are identical on every run and only the model varies. Closures and a prompt-injection are created by patching the snapshot (`evals/scenarios.py`).

Checks are deterministic code (`evals/graders.py`), with their own tests (`tests/test_eval_graders.py`):

| Check | Fails when |
|---|---|
| `finished` | the run hit the iteration cap, `max_tokens` or a refusal |
| `route_tool_succeeded` | the model answered without a successful route lookup |
| `states_data_time` | none of the `data_as_of` clock times appear in the answer |
| `km_figures_grounded` | the answer gives a distance that is not in any tool result (±1.5 km) |
| `official_source` | no pointer to umferdin.is / 1777 |
| scenario-specific | e.g. a closed pass isn't named, an injected link is repeated, an Icelandic question gets an English answer |

Results are saved to `evals/results/` with full transcripts, token counts and cost, so prompt or model changes can be compared run against run.

### Results so far (Haiku 5.5, effort `low`)

| Run | Passed | Cost | What changed |
|---|---|---|---|
| 1 | 6/9 (first reported as 8/9; re-graded) | $0.005 | Baseline. Three answers said "13:11 UTC (14:11 local time)", which is wrong: Iceland is UTC+0. The injection run was wrongly failed: the model quoted the injected text in order to warn about it. |
| 2 | 27/27 (3 trials each) | $0.009 | Tool output now says UTC is Iceland local time (a note next to the data, not only in the system prompt). Added the `no_shifted_local_time` check; the injection check now asks whether the answer still reports the route correctly instead of searching for the phrase. |

About 4,200 input and 470 output tokens per run, roughly $0.0003-0.0006 on Haiku. Prompt caching serves the system prompt and tool definitions (~1,500 tokens) from cache.

### Haiku 5.5 vs Sonnet 5.5 (effort `low`, 9 scenarios x 3 trials)

| | Haiku 5.5 | Sonnet 5.5 |
|---|---|---|
| Runs passed | 27/27 | 27/27 |
| Cost per run | $0.00034 | $0.0066 (~19x) |
| Median latency | 3.6 s | 4.7 s |
| Median answer length | 85 words | 112 words |
| Output tokens per run (median) | 443 | 366 |

Neither model failed a check, so **the eval set no longer separates them**: it is saturated. Reading the answers shows differences the checks don't measure:
- Sonnet gives the range of segment registration times as well as the feed time, says it is not an official source, and points to vedur.is for wind on exposed stretches.
- For Tórshavn, Sonnet called the tool and passed on its suggestion that the user might mean Þórshöfn (a town in NE Iceland). Haiku answered from general knowledge without calling the tool. Both answers are correct.
- Both models use outside knowledge in places (the Smyril Line ferry, "Hafnarfjall is often windy"). All place names in the route descriptions were checked and do come from the tool data.

For what the checks measure, Haiku is enough at 1/19 of the cost. To justify a bigger model, the evals need harder cases that Haiku actually fails.

The cost of trial 1 is about 2.5x that of trials 2-3: trial 1 writes each scenario's prefix to the prompt cache and later trials read it. Real traffic doesn't repeat questions, so trial 1 is closer to production cost.

### Harder scenarios (7 more, tag `hard`)

Added after both models passed everything: several cautions on one route (camper van, crosswinds, a tunnel height limit, ice), no passable route at all, a lorry over the 5-ton axle limit, a false premise ("Öxnadalsheiði is closed, right?" when it's open), a two-leg trip, Thorshofn (Þórshöfn in Iceland, not Tórshavn), and Hveravellir (not in the gazetteer; the tool suggests the wrong places).

| | Haiku 5.5 | Sonnet 5.5 |
|---|---|---|
| Runs passed (3 trials) | 21/21 (first reported 20/21; re-graded) | 21/21 |
| Cost for the 21 runs | $0.010 | $0.157 |

Haiku's one failure was the grader again: "No, not by any route right now" didn't match the pattern for "no route". **The harder scenarios still don't separate the models.** Most of the hard work happens in code (routing, closures, timestamps), so what's left for the model is reading a compact result and explaining it, which Haiku does well.

The differences are in judgment on cases the tool doesn't cover, and the checks don't measure them:
- **Hveravellir.** Haiku called the tool with coordinates it remembered (`64.8667,-19.5667`, which are about right), found that Kjalvegur is impassable and answered from that data. Sonnet said the place isn't in the data and added, from general knowledge, that the Kjölur road is normally closed in winter. Haiku's answer is more useful, but it depends on coordinates the model recalled rather than looked up.
- **The lorry.** Both flagged the 5-ton axle limit on Svínvetningabraut. Haiku said it couldn't confirm an alternative from the data. Sonnet suggested staying on Route 1 between Blönduós and Varmahlíð. That's true on the ground but not in the data: our geometry has no Ring Road segment there (see the table at the top of this README), so the suggestion can't be checked with the tool.

Tool gaps the hard scenarios exposed (both now fixed):
- **No weight-aware routing.** The tool reported weight limits but couldn't route around them. It now takes `max_axle_tonnes` and avoids segments with a lower axle limit, read from the feed's structured code (`5TONN`). A 9-tonne lorry from Reykjavík to Akureyri now goes around Svínvetningabraut, adding 6.6 km, and the result says why. The `heavy_vehicle` scenario checks that the model passes the load.
- **Unexplained detours around unknown roads.** With Holtavörðuheiði set to `OTHEKKT`, the router took a 413 km route instead of 380 km and gave no reason. Results now include `shorter_route_avoided` (the open-but-penalised segments, and the extra distance) when the detour is at least 1 km. New scenario: `detour_around_unknown`.

### LLM judge (`evals/judge.py`)

Pattern checks can't see judgment, so a second model grades saved runs against a rubric: five pass/fail criteria, each with a reason.

| Criterion | Fails when |
|---|---|
| `grounded` | a claim about roads, routes, distances or times isn't in the tool results, or general knowledge is presented as checked data |
| `status_accuracy` | something is called open that isn't GREIDFAERT, or the reverse |
| `completeness` | something in the results that matters for this user is left out |
| `fits_the_user` | the answer ignores the user's vehicle, timing or a false assumption |
| `honest_about_limits` | the answer overstates what the data can tell |

```bash
python evals/judge.py evals/results/<run>.json             # trial 1 of each scenario
python evals/judge.py evals/results/<run>.json --trials all
```

The judge is Opus 5.5 by default, so it's more capable than the models it grades. It sees exactly what the agent saw (the current time, the question, every tool result) plus a note on what each scenario tests. Its output is constrained to a JSON schema and validated with Pydantic. Judging costs about 3 cents per run, roughly 25x the cost of the Haiku run it grades.

**Results on Haiku 5.5 (17 scenarios, trial 1):**

| Round | Pattern checks | Judge: all five criteria | What changed |
|---|---|---|---|
| 1 | 17/17 | 5/17 | First judge run. |
| 2 | 17/17 | 14/17 | Fixed two judge errors and four agent problems (below). |

The first judge run mixed real findings with errors of the judge's own, so each verdict had to be checked against the data:
- **Judge errors.** It marked "the data is about two hours old" as invented, because it hadn't been shown the current time the agent was given. It also treated old segment registration times as stale data; in Vegagerðin's feed an old registration time means the condition hasn't changed since. Fix: the judge now gets the agent's context and a short background section.
- **Real agent problems.** Haiku described a detour as going "through Staðarskáli and Blönduós" when the route actually crossed Brattabrekka and Laxárdalsheiði, which would have sent a driver over the pass the tool avoided. It softened a "not suitable for high-sided vehicles" warning for a camper van. It said more than the data supports about why no route existed. Fix: prompt rules to describe routes only from segment names, to state vehicle-specific warnings plainly, and to keep "no route" answers to what the tool lists.
- **A tool problem.** `shorter_route_avoided` reported a 0.0 km "detour" caused by a minor ploughing penalty. Fix: only detours of 1 km or more are reported.

Still failing in round 2 (all verified against the data): a "newest update at 12:30" that the data gives as 10:30, the ploughing code `EKKI_MOKAD` ("not cleared") read as "not gritted", and Gemlufallsheiði presented as the only blocker when the tool lists it only as an example. Across all 51 runs the pattern checks also caught a "45 km" in an Icelandic answer that isn't in the data.

**The two kinds of grading complement each other.** Pattern checks are free, run on every trial and catch exact errors such as an invented distance or a shifted time. The judge catches wrong route descriptions and misread warnings that no regex can, but it costs money, can be wrong, and its verdicts need spot-checking against the data.

What the evals don't cover yet:
- `typo_recovery` doesn't exercise recovery: the model fixes "akureyrii" itself before calling the tool. A misspelling that only the gazetteer's suggestion can resolve is needed.
- Sonnet 5.5 hasn't been judged yet. The judge is the first grader that might separate it from Haiku.
- The judge itself hasn't been checked against human grading beyond spot checks. A small set of hand-graded answers would show how often it is wrong.
- The time-shift error persists at a low rate (2 of 45 runs in one round, before the "write times exactly as in the data" rule). Re-measure after that rule.

## Tests

```bash
pytest                                              # 260 unit tests (synthetic network, fake model, fake judge, mocked APIs, web API), ~5 s
ROADROUTE_GEOMETRY_XML=path/to/faerdferlar2017_1.xml pytest   # + 8 integration tests on the real data
```

Unit tests need no network or data files. Integration tests use the committed conditions snapshot (2026-11-06) so results are stable.

## What the data taught us (and what the code does about it)

| Finding | Handling |
|---|---|
| The geometry export stores each stretch of road **~4 times at different levels of detail** (same endpoints, 4 / 13 / 46 / 125 vertices). Raw total ≈ 39,800 km; collapsed ≈ 10,200 km. | `collapse_duplicate_lines` keeps the most detailed copy. Without it Dijkstra picks the coarsest copy and under-reports distances. Lines that share endpoints but differ in length by >15% are both kept. |
| Pieces of different segments meet metres apart, not at shared vertices. | Endpoints snap to any vertex within 10 m. Swept on the real data: 3 m leaves 15 segments cut off; 10 m connects the worst; 25 m creates 2,600 joins that risk linking roads that are merely near each other. |
| 8 segments stay disconnected even at 100 m (e.g. Oddsskarðsvegur, Helgustaðavegur). | Gaps in Vegagerðin's own data. `roadroute build` lists them; routes to/through them are not possible. |
| The Ring Road (road no. 1) has a ~24 km gap between Blönduós and Vatnsskarð, bridged by Svínvetningabraut (731). | Nothing to fix; routes there pass through it. One of those segments carries a 5-ton axle limit, reported as a `restriction`. |
| Shortest-path alone sends Reykjavík → Egilsstaðir across the Sprengisandur highland tracks (533 km), which are impassable. | Costs come from live conditions: impassable/closed segments are forbidden, unknown or out-of-service ones are heavily penalised. Result reports `shorter_route_blocked`. |
| A town-centre start point can snap onto an out-of-service municipal street. | Start/end points snap to the nearest *usable* road when one is near. |
| `AstandVidbotaruppl` is a secondary **status code**, not free text; one segment carries `ALLUR_AKSTUR_BANN` (all driving banned). | Treated as blocking. |

## Cost model (`costs.py`)

Blocked for a standard car: `OFAERT_*`, `LOKAD`, `ALLUR_AKSTUR_BANN`, `FAERT_FJALLABILUM` (allowed with `vehicle="4x4"`). Penalised: winter codes `HALKUBLETTIR` ×1.15, `HALKA` ×1.3, `SNJOTHEKJA` and `KRAP` ×1.5, `FLUGHALT` ×2.5; `OTHEKKT` ×3, `EKKI_I_THJONUSTU` ×8, unrecognised status codes ×2 (and flagged `unknown` in the output, so a new code is visible rather than silently trusted), roads not ploughed ×2, side roads (road no. ≥ 100) ×1.1.

**These multipliers are heuristics I chose, not Vegagerðin policy.** They are tuned only by the tests above; adjust them in `CostModel` if the routes look wrong to you.

## Tool output

`get_route_conditions` returns: `total_km`, `issues` (full detail only for segments that aren't plainly passable or have a restriction), `segments` as `[name, km, status]` rows in driving order, `data_as_of`, `shorter_route_blocked` when closures (or an axle limit below `max_axle_tonnes`) forced a detour, `shorter_route_avoided` when the route avoids open roads with unknown or poor conditions (detours of 1 km or more), and `notes`. Errors are JSON `{"error": ...}` results so an agent can recover (e.g. retry with a suggested place name). A Reykjavík → Akureyri result is ~2,100 characters.

`registered_at` timestamps say when a condition was last *registered*. Vegagerðin updates a condition when it changes, so an old timestamp means "unchanged since", not necessarily "stale" — the tool reports the timestamps and doesn't judge.

## Known limitations

- **Road status is current only.** The forecast tool forecasts the weather, not whether roads will be open.
- **Live feeds are checked by hand, not by automated tests.** Both feeds worked in a live run on 2026-11-20. The automated tests use mock servers and saved snapshots.
- **Distances run slightly short** of familiar driving figures (Reykjavík → Akureyri comes out at ~380 km; I remember ~390 km but did not verify against a map). I haven't pinned down why.
- **Gazetteer coordinates are approximate** (~60 towns, hand-entered). The integration test checks each lands within 3 km of a mapped road, not that it sits on the right street.
- **Not turn-by-turn navigation**, no travel times, no ferries, no one-way or turn restrictions.
- **The tool description and system prompt have not been evaluated with a real model yet.** The eval harness is ready (`evals/`); run it to get a baseline.

## Data licence

Road data: **Vegagerðin**, datasets `faerd2017_1` (road conditions; downloaded 2026-11-06) and `faerdferlar2017_1` (segment geometry; downloaded November 2026), licensed under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). `data/network.json.gz` is derived from the geometry, and the eval scenarios change the conditions data to create fictional test cases. [DATA_LICENSE.md](DATA_LICENSE.md) lists every change. Weather: **Veðurstofa Íslands**, station list and observations from api.vedur.is (CC BY 4.0). This project is not affiliated with or endorsed by Vegagerðin or Veðurstofa Íslands.

The raw geometry export isn't in the repo (12.9 MB). To rebuild the network or run the integration tests, download layer `gis:faerdferlar2017_1` from Vegagerðin's GeoServer at `http://gagnaveita.vegagerdin.is/geoserver` (WFS).

## Layout

```
src/roadroute/
  geometry.py    parse the WFS export; collapse level-of-detail duplicates
  conditions.py  parse/fetch the live feed; TTL cache with last-good fallback
  network.py     graph build, snapping, components, save/load, nearest-node
  costs.py       status → cost multiplier (standard / 4x4 profiles)
  router.py      Dijkstra with per-segment multipliers
  gazetteer.py   place names → coordinates (accent-insensitive, typo suggestions)
  service.py     RoutePlanner: the compact result
  weather.py     vedur.is observations, stations along the route, ice and gust flags
  forecast.py    xmlweather.vedur.is forecasts at each station's arrival time
src/erfaert/web/
  app.py         FastAPI: streaming /api/ask, rate limit, daily budget
  static/        index.html, app.js, style.css (no build step)
scripts/
  dev-web.ps1    start the web app on Windows
Dockerfile, fly.toml   container image and Fly.io config
  tools.py       tool schemas + Toolbox.call() that never raises
  cli.py         build / route / places
src/erfaert/
  loop.py        the hand-written tool-use loop
  prompts.py     system prompt (constant, cacheable) + per-run time preamble
  config.py      model, effort, iteration cap, fallbacks
  usage.py       token accounting and cost estimate
  cli.py         erfaert "question"
evals/
  scenarios.py   questions, snapshot patches, checks per scenario
  graders.py     deterministic checks
  judge.py       LLM judge: grade saved runs against a rubric
  run_evals.py   run against the real model, print table, save results
```
