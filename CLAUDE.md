# CLAUDE.md — batcontrol

batcontrol charges a home battery when grid prices are cheap and preserves it for expensive
hours, based on dynamic tariffs, solar forecast, and consumption forecast. Python 3.11-3.15
(primary target: 3.14, Docker image: 3.15). Full contribution guidelines:
[`.github/copilot-instructions.md`](.github/copilot-instructions.md)

## Commands

```bash
./run_tests.sh                                  # full suite + coverage (creates .venv via uv)
uv venv --python 3.14 --allow-existing          # setup only
uv pip install -e '.[test]' pylint autopep8     # lint tools are not part of the test extras
uv run pytest tests/ -k <name>                  # single test / subset
uv run pylint src/batcontrol                    # target score >= 9.0 (10 if achievable)
uv run autopep8 --in-place <file>               # PEP8 formatting
docker build -f Dockerfile.evcc-optimizer -t evcc-optimizer .   # separate evcc optimizer image
```

Dashboard (`frontend/`, only needed when touching the web UI):

```bash
cd frontend && npm ci && npm run build   # -> src/batcontrol/web/static (package data)
npm test                                 # vitest
npm run dev                              # against a running batcontrol on :8080
npm run dev:fixtures                     # against frozen fixtures, no backend needed
VITE_FIXTURE=battery-full npm run dev:fixtures
python scripts/dump_openapi.py           # docs/assets/openapi.json for the docs build
python scripts/verify_wheel_dashboard.py dist/*.whl
```

## Module Map

```
src/batcontrol/
  core.py                 # Main orchestrator
  logic/                  # Battery control decisions (default; `next` is an alias)
  inverter/               # Backends: Fronius HTTP, Fronius Modbus, MQTT, Dummy
  dynamictariff/          # Tariff providers: Awattar, Tibber, evcc, EnergyForecast, NetworkFees
  forecastsolar/          # Solar forecast: FCSolar, evcc, HA-ML, Solcast
  forecastconsumption/    # Consumption forecast: CSV, HomeAssistant
  fetcher/                # HTTP caching helper
  scheduler.py            # Main loop
  mqtt_api.py             # State publishing + runtime config overrides
  battery_accounting.py   # Origin and cost of the battery content, basis of the estimated
                          #   savings; reporting only, the control loop never reads it
  runtime_state.py        # Frozen per-cycle state groups shared by MQTT and the web API
  evcc_api.py             # evcc integration
  modes.py                # Inverter mode constants (core re-exports them)
  evopt/                  # evcc optimizer API: own entry point `python -m batcontrol.evopt`,
                          #   own port and config file, simulates the logic for evcc's request
  web/                    # Read-only HTTP API, dashboard and MCP server
    snapshot.py           #   immutable per-cycle forecast snapshot
    service.py            #   the single read path, shared by REST and MCP
    models.py routes.py   #   Pydantic responses + GET-only routes
    auth.py app.py        #   optional bearer token + application factory
    server.py mcp.py      #   uvicorn thread + MCP tools
    static/               #   built dashboard (npm output, package data)
frontend/                 # Vue 3 dashboard sources, built into web/static
config/batcontrol_config_dummy.yaml   # Every parameter, one-line comments; also the
                                      #   first-run template copied by entrypoint.sh
tests/                    # pytest suite (mirrors package layout)
docs/                     # MkDocs user docs -> https://mastr.github.io/batcontrol/
scripts/                  # Standalone verification/helper scripts (committed)
tmp/                      # Throwaway experiments — NEVER committed
```

## Architecture

- **Logic types:** `default` holds the full logic (price-based + peak shaving). `next` is kept
  only as a backwards-compatible alias subclass of `DefaultLogic` and adds no behaviour;
  selected via `battery_control.type` in config.
- **Factory pattern:** inverter, tariff, and forecast providers all use `*_interface.py` base
  classes with a factory in `<module>.py`. New providers: implement the interface, register in
  the factory, add config keys.
- **Expert tuning:** `battery_control_expert` config block sets attributes directly on logic
  instances.
- **MQTT API:** publishes state and accepts runtime overrides (min/max SoC, charge rate) via
  retained topics.
- **Interval resolution:** 15-minute internally — see `interval_utils.py` and
  `docs/development/15-min-transform.md`.
- **Decision trace:** every control-cycle decision (discharge rule, grid recharge, peak
  shaving, solar limit, external overrides like evcc/API/grid-charge-lock) is recorded as a
  `DecisionRecord` in a `DecisionTrace` (`logic/decision_trace.py`), collected into an
  in-memory `DecisionJournal` (`decision_journal.py`) that notifies listeners on a mode or
  value change (listeners registered with `refresh=True` also on a reason change and every
  15 min). The MQTT "Decision" sensor (`mqtt_api.py`) is the first listener. See
  `docs/development/decision-trace.md` and `docs/features/decision-sensor.md`.
- **Read-only web layer:** `web/` serves the REST API, the dashboard and the MCP server from one
  port, all `GET`. Both transports read through `web/service.py` - one source of truth for field
  names, units and rounding. The service reads only values the control loop has already cached,
  never the `get_*` accessors, because those fetch from the inverter and would reset the loop's
  cache flags from a web thread. Forecasts come from one frozen `ForecastSnapshot` the loop
  publishes per cycle, so a request can never mix two cycles. The other per-cycle values live in
  frozen dataclasses in `runtime_state.py` (`BatteryState`, `CalculationResult`, `SolarMetrics`,
  `PeakShavingState`, `ConfiguredParameters`), replaced by one assignment each; per-inverter
  values are cached by each inverter as `api_values` (`inverter/api_values.py`). MQTT publishes
  from the same objects - a value computed for one transport only is a bug: every MQTT value has
  a REST counterpart (table in `dashboard-spec.md`). Anything a second client would have to
  re-implement belongs in the service layer or the core, not in the dashboard.
  Specs: `docs/development/mcp-spec.md`, `docs/development/dashboard-spec.md`.
- **evcc optimizer API (experimental, documented as such):** a separate program, `python -m batcontrol.evopt [--config PATH]`
  (`evopt/__main__.py`), never started by `python -m batcontrol` and independent of the control
  loop - `core.py` knows nothing about it. It answers evcc's `POST /optimize/charge-schedule` with
  the real logic run as a hypothetical rolling simulation (one frozen `LogicContext` built at
  startup, vehicles planned in `ev_planner.py`, home battery = entries with `s_capacity > 0`,
  status always `Feasible`). Own FastAPI app, own port 7050, own self-contained file
  `config/evcc_optimizer.yaml` (template `config/evcc_optimizer_dummy.yaml`; `timezone` plus the
  logic sections under their main-config names and a few optimizer keys, accepted keys listed in
  `evopt/config.py`); it never reads `batcontrol_config.yaml`. Both programs parse the logic
  sections (`battery_control`, `battery_control_expert`, `peak_shaving`) with
  `logic/parameters.py` - a logic default or parsing rule lives only there, never in `core.py`;
  `tests/batcontrol/logic/test_parameters_parity.py` checks both build the same logic inputs.
  A new optimizer key goes into the loader allow-list and the template -
  `tests/batcontrol/evopt/test_config.py` fails otherwise.
  `web/` stays GET-only. The simulation never touches an inverter, the `CommonLogic` singleton or
  the `DecisionJournal`. Own Docker image: `Dockerfile.evcc-optimizer` +
  `entrypoint_evcc_optimizer.sh` (no dashboard stage, port 7050, volume `/app/config`), pushed by
  `docker-image.yml` as `<registry image>-evcc-optimizer`; the main image ships the package (it
  installs the same wheel) but never starts or exposes it. `Dockerfile.evcc-optimizer` copies the builder stage, uv pin, install line, labels
  and ENV of `Dockerfile` - a change to one of those in `Dockerfile` goes into both files.
  Docs: `docs/integrations/evcc-optimizer.md`,
  `docs/development/evcc-optimizer-plan.md`.

## Change Checklist

1. New config parameter -> **ask the maintainer first**, do not add one on your own. Every
   parameter in `config/batcontrol_config_dummy.yaml` is permanent surface: the file is also
   the first-run template that `entrypoint.sh` copies for new Docker users, and each key has
   to be carried, mirrored into the HA add-on (step 5) and supported forever. Propose the
   parameter with its intended default and wait for a decision; a sensible hardcoded default
   or an existing key is usually the better answer than a new knob.
   Once approved, or when changing an existing parameter:
   - add/update it in `config/batcontrol_config_dummy.yaml` with a **one-line** comment
     (`# what it does, unit, Default: x`) - that file is a parameter list, not a manual, so
     the long explanation belongs in `docs/`, never there.
   - **document it under `docs/` - this is mandatory, not optional.** Put it in the matching
     page (`docs/configuration/*` for config sections, `docs/features/*` for behaviour) and
     register new pages in `mkdocs.yml`. A parameter that exists only in the YAML counts as
     undocumented and is not done.
2. New functionality -> add pytest in `tests/`; bug fix -> add a regression test for the bug.
3. User-facing behavior -> update or add a page under `docs/` and register new pages in
   `mkdocs.yml`.
4. Run `./run_tests.sh` and pylint before committing.
5. Config parameters must also be mirrored into the Home Assistant add-on repo
   (`MaStr/batcontrol_ha_addon`: `options:` + `schema:` in the add-on `config.yaml`). That repo
   ships a `port-batcontrol-change` skill which automates the steps.
6. New/changed control-flow branch that decides or overrides the inverter mode (in `core.py`
   or `logic/default.py`) -> add/extend a `DecisionRecord` (see
   `logic/decision_records.py` for the shared discharge/grid-recharge builders, `core.py`'s
   `__override_scope`/`__record_clamp` for overrides outside the logic) and a plain-language
   entry in `_REASON_EXPLANATIONS` (`logic/decision_trace.py`). Update the reason-code table in
   `docs/development/decision-trace.md`. Skipping this makes the change invisible to the
   Decision sensor and to the journal's `add_listener()` endpoint — no error is raised, so this
   is easy to miss in review.
7. New REST endpoint or MCP tool -> it is only done when all of these exist: the Pydantic model
   with the **unit in every numeric field's description**, the matching MCP tool (or a note why
   not), a test, the path added to the contract list `API_PATHS` in
   `tests/batcontrol/web/conftest.py`, the entry in `docs/integrations/rest-api.md`, and -
   if the dashboard uses it - the mapping in `frontend/src/lib/api.js`. The API is read-only:
   adding a non-GET route fails `tests/batcontrol/web/test_readonly.py`, which is the point.

## Releasing

Use the `release` skill (`.claude/skills/release/SKILL.md`). Short version: versions are
managed by bump-my-version (`pyproject.toml` + `src/batcontrol/__pkginfo__.py`, never edit by
hand); the `Prepare Release` workflow drops the `dev` suffix, builds the wheel, and creates a
draft GitHub release + version-bump PR; the pushed tag triggers the Docker build; afterwards
`main` is bumped to the next `dev` version and the release is promoted into the HA add-on repo
(`release-addon` skill there).

## CLI

```
python -m batcontrol [--config PATH] [--one-shot]
```

- `--one-shot` — fetch data, run the control loop once, then exit. Useful for testing. Not `--once`.

## Known Pitfalls

- ASCII-only in source code — no umlauts, special chars, emoji, even in log messages. Does not
  apply to documentation in `docs/`.
- `peak_shaving` is a top-level section of the config, like `battery_control` and
  `battery_control_expert` (not nested); `evcc_optimizer.yaml` uses the same names and nesting.
- `§14a EnWG` dynamic network fees live in `dynamictariff/network_fees.py`.
- `resilient_wrapper.py` wraps inverter calls — test with the wrapper, not the raw backend.
- Never commit anything from `tmp/`.
- The HA add-on Dockerfiles in `MaStr/batcontrol_ha_addon` copy `entrypoint_ha.sh`,
  `config/load_profile_default.csv`, and the `config/` folder from this repo by path — renaming
  or moving these files breaks the add-on build.
- Branch names: `copilot/feature-name` or `copilot/bugfix-name` (unless the harness assigns one).
- `Reason` codes (`logic/decision_trace.py`) are a stable, externally consumed contract (HA
  "Decision" sensor, decision journal listeners) — add new ones rather than renaming existing
  ones. A reason without an entry in `_REASON_EXPLANATIONS` still works (falls back to a
  readable version of the code itself) but should get one.
- **Timestamps: the REST API and MCP use epoch milliseconds, MQTT uses epoch seconds.** The
  decision trace keeps its ISO timestamp because it is the same object MQTT publishes; the API
  adds `decided_at`/`mode_changed_at` in ms next to it.
- **`value` is Wh per forecast slot, `power_w` is W.** At 15-minute resolution they differ by a
  factor of four. Both carry the unit in their field description for that reason.
- `/api/v1/config` is an explicit allow-list built from core attributes and must never read
  `self.config` — that is what keeps inverter passwords and tariff tokens unreachable by
  construction, not by filtering.
- Dashboard assets are **built by npm and shipped as package data**. A source checkout without
  Node has none and serves a hint page; that is normal, and the tests force both branches. The
  release workflow builds them and `scripts/verify_wheel_dashboard.py` fails the release if they
  are missing — the HA stable add-on installs nothing but that wheel.
- **Nothing in the web layer may load from the network.** Fonts and Swagger UI are bundled,
  because batcontrol runs in homes without internet egress and behind HA ingress.
  `npm run build` fails on an external asset reference. An asset only ships if something imports
  it — files that must ship verbatim (license texts) belong in `frontend/public/`.
- Ingress and reverse proxies serve the dashboard under a path prefix, so Vite uses
  `base: './'` and the API base URL comes from `document.baseURI`. Absolute asset paths break it.
