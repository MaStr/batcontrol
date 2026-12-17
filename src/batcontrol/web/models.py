""" Response models for the read-only API

The field descriptions in here are not decoration: they are what Swagger UI
renders, what `openapi.json` carries and what the MCP tool descriptions reuse.
Units belong in the description of every numeric field - a bare "energy" field
has caused enough confusion between Wh per interval and W already.

Timestamps are epoch **milliseconds** throughout the API. The MQTT API uses
epoch seconds; the conversion happens in the service layer.
"""
from typing import Any, Dict, Generic, Optional, TypeVar, Union

from pydantic import BaseModel, Field

DataT = TypeVar('DataT')


class Envelope(BaseModel, Generic[DataT]):
    """ Common response envelope. Every endpoint answers in this shape. """
    ok: bool = Field(True, description='False only in an error response.')
    timestamp: int = Field(
        ...,
        description='Server time when the response was built, epoch ms.')
    data: DataT = Field(..., description='The payload.')


class ErrorEnvelope(BaseModel):
    """ Envelope of every non-2xx response of the REST API. """
    ok: bool = Field(False, description='Always false in an error response.')
    timestamp: int = Field(
        ...,
        description='Server time when the response was built, epoch ms.')
    error: str = Field(
        ...,
        description='Stable, machine readable error code: no_data_yet,'
                    ' forecast_expired, not_found, unauthorized,'
                    ' method_not_allowed, invalid_query or internal_error.')
    detail: str = Field(..., description='Human readable explanation.')


class Health(BaseModel):
    """ Liveness of the batcontrol process and its control loop. """
    status: str = Field(..., description='Always "ok" when reachable.')
    version: str = Field(..., description='batcontrol version.')
    has_data: bool = Field(
        ...,
        description='True once the first control cycle has produced forecasts.')
    last_evaluation: Optional[int] = Field(
        None, description='Start of the last control cycle, epoch ms.')
    cycle_age_seconds: Optional[float] = Field(
        None, description='Seconds since the last control cycle.')
    evaluation_interval_seconds: int = Field(
        ..., description='Nominal seconds between two control cycles.')
    stale: bool = Field(
        ...,
        description='True when the data must not be presented as current:'
                    ' the control loop has missed several cycles, or its'
                    ' forecast has not been refreshed for as long (for'
                    ' example while the tariff provider fails), or no cycle'
                    ' has completed since startup.')


class Version(BaseModel):
    """ Version and runtime identification. """
    version: str = Field(..., description='batcontrol version.')
    git_sha: Optional[str] = Field(
        None, description='Git commit of the build, if the image provides it.')
    runtime_env: str = Field(
        ...,
        description='Where batcontrol runs: docker, home_assistant_addon-ng,'
                    ' or source.')
    interval_minutes: int = Field(
        ..., description='Forecast slot width in minutes: 15 or 60.')
    timezone: str = Field(..., description='Configured local timezone.')


class Status(BaseModel):
    """ What batcontrol is doing right now. """
    mode: Optional[int] = Field(
        None,
        description='Inverter mode: -1 force charge from grid, 0 avoid'
                    ' discharge, 8 limit PV charge rate, 10 allow discharge.'
                    ' None before the first decision.')
    mode_code: str = Field(
        ...,
        description='Machine readable mode, same vocabulary as the decision'
                    ' trace (e.g. allow_discharging).')
    mode_label: str = Field(
        ..., description='Display label, e.g. "ALLOW DISCHARGE".')
    control_source: Optional[str] = Field(
        None,
        description='Who set the current mode: optimizer, api or evcc.')
    charge_rate: Optional[float] = Field(
        None, description='Forced grid charge rate in W, 0 when not charging.')
    limit_battery_charge_rate: int = Field(
        ...,
        description='Dynamic PV charge rate limit in W. -1 means no limit.')
    api_override_active: bool = Field(
        ..., description='True while an external override holds the mode.')
    discharge_blocked: bool = Field(
        ..., description='True while an external consumer (evcc) blocks'
                         ' discharging.')
    grid_charge_locked: bool = Field(
        ...,
        description='True while grid charging is locked externally'
                    ' (HEMS or grid operator, section 14a EnWG).')
    last_evaluation: Optional[int] = Field(
        None, description='Start of the last control cycle, epoch ms.')
    next_evaluation: Optional[int] = Field(
        None,
        description='When the next cycle is due, epoch ms. Poll against this'
                    ' instead of a fixed interval.')
    evaluation_interval_seconds: int = Field(
        ..., description='Nominal seconds between two control cycles.')
    online: bool = Field(
        ...,
        description='False when the data is stale: the control loop or its'
                    ' forecast has not been refreshed for several cycles.'
                    ' Same rule as /health stale.')
    mode_changed_at: Optional[int] = Field(
        None,
        description='When the mode last actually changed, epoch ms. Not the'
                    ' last refresh, so a UI can show "since HH:MM". Null'
                    ' until the first change after a restart.')


class SocLimits(BaseModel):
    """ The inverter's own SoC window. """
    min_soc: Optional[float] = Field(
        None, description='Lowest SoC the inverter will discharge to, percent.')
    max_soc: Optional[float] = Field(
        None, description='Highest SoC the inverter will charge to, percent.')


class AccountingQuality(BaseModel):
    """ How complete the data is that the battery accounting is based on. """
    accurate: bool = Field(
        ..., description='False while more than 3 percent of the last 24 h'
                         ' are missing, e.g. after the first start or an'
                         ' outage: not enough data, do not rely on the value.')
    tracked_percent: float = Field(
        ..., description='Share of the last 24 h batcontrol has tracked the'
                         ' battery, in percent (0-100).')


class BatteryContent(BaseModel):
    """ Where the energy between min_soc and max_soc came from and what it
    cost. An estimate from the SoC and the forecast, without losses. """
    grid_energy: float = Field(
        ..., description='Energy from the grid in Wh. Discharging uses it up'
                         ' first. Content of unknown origin counts here.')
    pv_energy: float = Field(
        ..., description='Energy from PV in Wh.')
    grid_cost: float = Field(
        ..., description='What grid_energy cost, in the currency of'
                         ' `currency`. Negative after charging at negative'
                         ' prices.')
    pv_cost: float = Field(
        ..., description='What pv_energy cost, in the currency of `currency`.'
                         ' Always 0 for now: no feed-in tariff.')
    average_price: Optional[float] = Field(
        None, description='Mean price of the content in `currency` per kWh.'
                          ' Null for an empty battery.')
    currency: str = Field(
        ..., description='ISO 4217 code of the costs (utility.currency).')
    data_quality: AccountingQuality = Field(
        ..., description='Whether enough data was tracked for these values.')


class Battery(BaseModel):
    """ Battery state and the limits the dashboard's SOC grid needs.

    Every energy value is in Wh and may be null while the inverter has not
    been read yet - null means unknown, never zero.
    """
    soc: Optional[float] = Field(
        None, description='State of charge in percent (0-100).')
    max_energy_capacity: Optional[float] = Field(
        None, description='Battery capacity in Wh up to max_soc, i.e. gross'
                    ' capacity * max_soc / 100 (not reduced by min_soc).')
    gross_energy_capacity: Optional[float] = Field(
        None, description='Battery capacity in Wh without the max_soc'
                    ' reduction. SoC percentages refer to this value.')
    stored_energy_capacity: Optional[float] = Field(
        None, description='Energy stored in the battery in Wh.')
    stored_usable_energy_capacity: Optional[float] = Field(
        None,
        description='Stored energy in Wh that may actually be discharged,'
                    ' i.e. above the inverter min_soc.')
    reserved_energy_capacity: Optional[float] = Field(
        None,
        description='Energy in Wh the logic wants to hold back for upcoming'
                    ' expensive hours. This is the raw demand and can exceed'
                    ' the battery capacity; see'
                    ' reserved_energy_capacity_effective.')
    reserved_energy_capacity_effective: Optional[float] = Field(
        None,
        description='reserved_energy_capacity in Wh capped to what the'
                    ' battery can hold back: between min_soc and the lower of'
                    ' max_soc and always_allow_discharge_limit.')
    free_capacity: Optional[float] = Field(
        None, description='Capacity in Wh still free for charging.')
    always_allow_discharge_limit_capacity: Optional[float] = Field(
        None,
        description='always_allow_discharge_limit as stored energy in Wh:'
                    ' the limit is a real SoC, so this is the capacity at'
                    ' 100 % SoC * limit, independent of max_soc. Only while'
                    ' max_soc is unknown, max_energy_capacity * limit.')
    always_allow_discharge_limit_percent: Optional[float] = Field(
        None,
        description='Above this SoC discharging is always allowed, percent.')
    max_charging_from_grid_limit_percent: Optional[float] = Field(
        None,
        description='Grid charging stops at this SoC, percent.')
    effective_min_grid_charge_soc_percent: Optional[float] = Field(
        None,
        description='Minimum grid charge target the logic applied in the last'
                    ' cycle, percent. Null when min_grid_charge_soc is not'
                    ' configured.')
    content: Optional[BatteryContent] = Field(
        None,
        description='Energy above min_soc by origin, with its cost. Null'
                    ' until the first control cycle.')
    soc_limits: SocLimits = Field(..., description='Inverter SoC window.')


class CurrentPrice(BaseModel):
    """ The price situation right now. """
    current: Optional[float] = Field(
        None,
        description='Price of the current slot in currency/kWh. Taken from the'
                    ' price forecast, so it is always populated regardless of'
                    ' which decision path ran.')
    current_ts: int = Field(
        ..., description='Start of the current price slot, epoch ms.')
    unit: str = Field(
        ..., description='Price unit, currency/kWh (e.g. EUR/kWh), the'
                         ' currency being utility.currency.')
    currency: str = Field(
        ..., description='ISO 4217 code of the prices (utility.currency),'
                         ' e.g. EUR. A label only, prices are not converted.')
    interval_minutes: int = Field(
        ..., description='Slot width in minutes: 15 or 60.')
    min_dynamic_price_difference: Optional[float] = Field(
        None,
        description='Price delta in currency/kWh that a future slot has to beat'
                    ' before batcontrol charges from the grid for it.')


class Current(BaseModel):
    """ Everything the dashboard header and price block need in one call. """
    version: str = Field(..., description='batcontrol version.')
    price: CurrentPrice = Field(..., description='Current price situation.')
    soc: Optional[float] = Field(None, description='State of charge, percent.')
    soc_limits: SocLimits = Field(..., description='Inverter SoC window.')


class PricePoint(BaseModel):
    """ One price slot. """
    slot: int = Field(
        ..., description='Index, 0 being the slot that contains the current'
                         ' time.')
    time_start: int = Field(..., description='Slot start, epoch ms.')
    time_end: int = Field(..., description='Slot end, epoch ms.')
    value: float = Field(..., description='Price in currency/kWh.')


class PriceStatus(BaseModel):
    """ Price statistics over the next 24 hours.

    The window starts at the current slot and spans 24 hours, independent of
    the horizon the optimizer works on. All values are per slot at the
    configured resolution (interval_minutes).
    """
    run_time: Optional[int] = Field(
        None, description='Control cycle the prices belong to, epoch ms.')
    interval_minutes: int = Field(
        ..., description='Slot width in minutes: 15 or 60.')
    unit: str = Field(
        ..., description='Price unit, currency/kWh (e.g. EUR/kWh), the'
                         ' currency being utility.currency.')
    window_hours: int = Field(
        ..., description='Nominal window length in hours.')
    window_start: int = Field(
        ..., description='Start of the window (the current slot), epoch ms.')
    window_end: int = Field(
        ..., description='End of the last slot in the window, epoch ms.')
    slot_count: int = Field(
        ..., description='Number of slots in the window.')
    complete: bool = Field(
        ...,
        description='False when the price forecast ends before the window'
                    ' does, so the statistics cover less than 24 hours.')
    current: PricePoint = Field(..., description='The current slot.')
    rank: int = Field(
        ...,
        description='Rank of the current price in the window, 1 being the'
                    ' cheapest slot. Equal prices share a rank.')
    min: PricePoint = Field(
        ..., description='Cheapest slot in the window, currency/kWh. The earliest'
                         ' one on a tie.')
    max: PricePoint = Field(
        ..., description='Most expensive slot in the window, currency/kWh. The'
                         ' earliest one on a tie.')
    average: float = Field(
        ..., description='Mean slot price over the window in currency/kWh.')
    spread: float = Field(
        ..., description='max minus min in currency/kWh.')
    min_dynamic_price_difference: Optional[float] = Field(
        None,
        description='Price delta in currency/kWh that a future slot has to beat'
                    ' before batcontrol charges from the grid for it. Null'
                    ' before the logic has run.')


class SolarMetrics(BaseModel):
    """ Surplus indicators derived from the forecast in the last cycle.

    Energies are Wh. "Above min_soc" means usable energy, not the stored
    total.
    """
    solar_active: bool = Field(
        ..., description='True when the current slot has solar production.')
    solar_surplus_wh: float = Field(
        ...,
        description='Expected solar energy in Wh that does not fit into the'
                    ' battery - while producing, in the current production'
                    ' window; otherwise in the next one, after the battery'
                    ' has bridged the time until it starts. Above 0 means'
                    ' there is surplus to use.')
    pv_start_battery_wh: float = Field(
        ...,
        description='Usable battery energy in Wh (above min_soc) at the slot'
                    ' where production first exceeds consumption. 0 means'
                    ' the battery runs empty before that.')
    forecast_min_battery_wh: float = Field(
        ...,
        description='Lowest usable battery energy in Wh (above min_soc) over'
                    ' the forecast horizon. 0 means a shortage is expected.')


class PeakShavingStatus(BaseModel):
    """ What peak shaving decided in the last cycle.

    The parameters are in /config; this is the runtime outcome. The reason
    codes are the ones of the decision trace.
    """
    enabled: bool = Field(
        ...,
        description='The switch as it is now, including a runtime change via'
                    ' MQTT.')
    active: bool = Field(
        ...,
        description='True when peak shaving was evaluated in the last cycle:'
                    ' enabled and not suspended.')
    suspended_by: Optional[str] = Field(
        None,
        description='Reason code when evcc suspended peak shaving for the'
                    ' cycle (EVCC_CHARGING, EVCC_EV_EXPECTS_PV_SURPLUS).')
    charge_limit_w: int = Field(
        ...,
        description='Resulting PV charge limit in W after all rules and the'
                    ' evcc guard. -1 means no limit.')
    outcome: Optional[str] = Field(
        None,
        description='Outcome of the peak shaving rule, e.g. limit_set,'
                    ' not_needed or skipped.')
    reason: Optional[str] = Field(
        None, description='Reason code of that outcome.')
    solar_limit_outcome: Optional[str] = Field(
        None,
        description='Outcome of the feed-in (solar cap) rule, configured as'
                    ' part of peak shaving.')
    solar_limit_reason: Optional[str] = Field(
        None, description='Reason code of that outcome.')


class ScheduleSlot(BaseModel):  # pylint: disable=too-many-instance-attributes
    """ One planned slot of the schedule preview. """
    time_start: int = Field(..., description='Slot start, epoch milliseconds.')
    time_end: int = Field(..., description='Slot end, epoch milliseconds.')
    mode: int = Field(
        ...,
        description='Planned inverter mode: -1 force charge from the grid,'
                    ' 0 avoid discharge, 8 limit PV charge rate, 10 allow'
                    ' discharge.')
    mode_code: str = Field(..., description='Machine readable mode code.')
    mode_label: str = Field(..., description='Display label of the mode.')
    soc_start_percent: float = Field(
        ...,
        description='Simulated SoC in percent at the start of the slot; for'
                    ' the current slot the SoC now.')
    soc_percent: float = Field(
        ..., description='Simulated SoC in percent at the end of the slot.')
    stored_energy_wh: float = Field(
        ..., description='Simulated stored energy in Wh at the end of the'
                         ' slot.')
    battery_energy_wh: float = Field(
        ...,
        description='Energy in Wh into (positive) or out of (negative) the'
                    ' battery during the slot.')
    grid_charge_energy_wh: float = Field(
        ..., description='Part of battery_energy_wh charged from the grid,'
                         ' in Wh.')
    production_wh: float = Field(
        ..., description='Forecast PV energy in Wh in the slot (the remaining'
                         ' part for the current slot).')
    consumption_wh: float = Field(
        ..., description='Forecast consumption in Wh in the slot (the'
                         ' remaining part for the current slot).')
    charge_rate_w: Optional[int] = Field(
        None, description='Grid charge rate in W; only in mode -1.')
    charge_limit_w: Optional[int] = Field(
        None, description='PV charge limit in W; only in mode 8.')
    lookahead_hours: float = Field(
        ...,
        description='Hours of forecast left after the end of the slot. The'
                    ' logic plans less reliably near the end of the forecast.')


class Schedule(BaseModel):
    """ The 24 h schedule preview: planned modes and simulated SoC. """
    computed_at: int = Field(
        ..., description='When the plan was computed, epoch milliseconds.')
    interval_minutes: int = Field(
        ..., description='Slot length in minutes (15 or 60).')
    horizon_end: int = Field(
        ...,
        description='End of the forecast the plan is based on, epoch'
                    ' milliseconds. Nothing after it can be planned.')
    gross_capacity_wh: float = Field(
        ..., description='Battery capacity in Wh at 100 % SoC.')
    min_soc: Optional[float] = Field(
        None, description='MIN_SOC in percent; null when unknown.')
    max_soc: Optional[float] = Field(
        None, description='MAX_SOC in percent; null when unknown.')
    overrides: list[str] = Field(
        ...,
        description='Active interventions the plan ignores: api_mode,'
                    ' discharge_block, grid_charge_lock, evcc_peak_shaving.')
    currency: str = Field(
        ..., description='ISO 4217 code of estimated_savings'
                         ' (utility.currency).')
    estimated_savings: float = Field(
        ...,
        description='Estimated savings of the plan in the currency of'
                    ' `currency`, compared with a battery without batcontrol'
                    ' that always takes solar surplus and always discharges.'
                    ' Energy charged or held back earlier counts when the'
                    ' plan uses it, minus its grid price at that time.'
                    ' Extra energy left in the battery at the end is not'
                    ' valued. No losses, no feed-in tariff. Negative when'
                    ' the plan costs more.')
    estimated_savings_quality: AccountingQuality = Field(
        ..., description='Whether enough data was tracked to know what was'
                         ' charged or held back before the plan.')
    slots: list[ScheduleSlot] = Field(
        ...,
        description='From the start of the current hour (past quarters as'
                    ' planned) to the full hour after now + 24 h, or to the'
                    ' end of the forecast.')


class InverterRef(BaseModel):
    """ One inverter in the list. """
    id: int = Field(..., description='Inverter id, the N of /inverter/{N}'
                                     ' and of the inverters/N/ MQTT topics.')
    type: Optional[str] = Field(
        None, description='Backend type from the configuration.')


class InverterList(BaseModel):
    """ The inverters behind batcontrol. """
    count: int = Field(..., description='Number of inverters.')
    inverters: list[InverterRef] = Field(..., description='Inverters by id.')


class Inverter(BaseModel):
    """ Values of one inverter, read once in the last control cycle.

    Energies in Wh, rates in W, SoC in percent.
    """
    id: int = Field(..., description='Inverter id.')
    type: Optional[str] = Field(
        None, description='Backend type from the configuration.')
    read_at: Optional[int] = Field(
        None, description='When the values were read, epoch ms.')
    soc: Optional[float] = Field(
        None, description='State of charge, percent.')
    capacity: Optional[float] = Field(
        None, description='Gross battery capacity in Wh.')
    max_capacity: Optional[float] = Field(
        None, description='Capacity up to max_soc in Wh.')
    usable_capacity: Optional[float] = Field(
        None, description='Capacity between min_soc and max_soc in Wh.')
    stored_energy: Optional[float] = Field(
        None, description='Stored energy in Wh.')
    stored_usable_energy: Optional[float] = Field(
        None, description='Stored energy above min_soc in Wh.')
    free_capacity: Optional[float] = Field(
        None, description='Capacity in Wh still free up to max_soc.')
    min_soc: Optional[float] = Field(
        None, description='Lowest SoC this inverter discharges to, percent.')
    max_soc: Optional[float] = Field(
        None, description='Highest SoC this inverter charges to, percent.')
    max_grid_charge_rate: Optional[float] = Field(
        None, description='Maximum grid charge rate in W.')
    max_pv_charge_rate: Optional[float] = Field(
        None, description='Maximum PV charge rate in W, 0 means no limit.')
    min_pv_charge_rate: Optional[float] = Field(
        None, description='Minimum PV charge rate in W, 0 means no minimum.')
    min_charge_rate: Optional[float] = Field(
        None, description='Minimum grid charge rate in W.')
    extra: Dict[str, Any] = Field(
        default_factory=dict,
        description='Backend specific values, e.g. em_mode and em_power (W)'
                    ' of a Fronius inverter.')


class ForecastSlot(BaseModel):
    """ One forecast interval. """
    slot: int = Field(
        ...,
        description='Index, 0 being the interval that contains the current'
                    ' time.')
    time_start: int = Field(..., description='Slot start, epoch ms.')
    time_end: int = Field(..., description='Slot end, epoch ms.')
    value: float = Field(
        ...,
        description='The series value: currency/kWh for prices, Wh per slot for'
                    ' energy series.')
    power_w: Optional[float] = Field(
        None,
        description='Average power over the slot in W. Energy series only.'
                    ' At 15-minute resolution this is four times the Wh'
                    ' value, not the same number.')


class ForecastWindow(BaseModel):
    """ Paging metadata shared by every forecast response.

    Slot 0 is the slot containing the current time, so all counts start
    there - not at the start of the control cycle's forecast.
    """
    run_time: Optional[int] = Field(
        None, description='Control cycle this forecast belongs to, epoch ms.')
    interval_minutes: int = Field(..., description='Slot width in minutes.')
    total_count: int = Field(
        ..., description='Number of slots from the current slot to the end of'
                         ' the forecast horizon.')
    returned_count: int = Field(
        ..., description='Number of slots in this response.')
    offset: int = Field(
        ..., description='Slot index this window starts at, 0 being the'
                         ' current slot.')
    has_more: bool = Field(
        ..., description='True when further slots exist beyond this window.')
    next_offset: Optional[int] = Field(
        None,
        description='Offset to request next, or null when the horizon ends'
                    ' here.')


class ForecastSeries(ForecastWindow):
    """ One forecast series, windowed by limit/offset. """
    unit: str = Field(
        ..., description='currency/kWh for prices (e.g. EUR/kWh), Wh for'
                         ' energy series.')
    slots: list[ForecastSlot] = Field(..., description='The slots, in order.')


class ForecastBundle(ForecastWindow):
    """ All four series of one control cycle, for a single poll. """
    price: list[ForecastSlot] = Field(
        ..., description='Electricity price per slot in currency/kWh.')
    consumption: list[ForecastSlot] = Field(
        ..., description='Forecast household consumption in Wh per slot.')
    production: list[ForecastSlot] = Field(
        ..., description='Forecast solar production in Wh per slot.')
    net_consumption: list[ForecastSlot] = Field(
        ...,
        description='Consumption minus production in Wh per slot. Negative'
                    ' means surplus solar energy.')


class Decision(BaseModel):
    """ The latest decision and the trace that explains it.

    `trace`, `decisive` and `event` are passed through from the decision
    journal. Their inner shape is documented in
    docs/development/decision-trace.md and deliberately not pinned down here,
    because the inputs of a record differ per reason code.
    """
    decided_at: Optional[int] = Field(
        None, description='When this decision was taken, epoch ms.')
    trace: dict = Field(
        ...,
        description='The full trace: timestamp, decided_by and records. Its'
                    ' own timestamp is ISO 8601, because the trace is the'
                    ' same object the MQTT Decision sensor publishes.')
    status_text: Optional[str] = Field(
        None,
        description='Resulting mode plus a plain language reason, the same'
                    ' text the Home Assistant Decision sensor shows.')
    explanation: Optional[str] = Field(
        None, description='Plain language "why" of the decisive step.')
    decisive: Optional[dict] = Field(
        None, description='The record that determined the outcome.')
    event: Optional[dict] = Field(
        None,
        description='The last status *change*, including the mode transition.'
                    ' This is not the latest evaluation: it only moves when'
                    ' the mode or value changes, or every 15 minutes. Render'
                    ' the records from `trace`, not from here.')
    event_at: Optional[int] = Field(
        None,
        description='When that status change happened, epoch ms. Compare it'
                    ' with decided_at to see how much older it is.')


class DecisionHistory(BaseModel):
    """ A window into the in-memory decision journal. """
    count: int = Field(..., description='Number of traces returned.')
    limit: int = Field(..., description='Requested maximum.')
    traces: list[dict] = Field(
        ..., description='Traces, oldest first.')


class BatteryControlConfig(BaseModel):
    """ The parameters that drive the price decision. """
    type: str = Field(..., description=(
        'Logic type: default (or its alias next) or default_max_charge.'))
    min_price_difference: Optional[float] = Field(
        None, description='Absolute price delta in currency/kWh to justify charging.')
    min_price_difference_rel: Optional[float] = Field(
        None, description='Relative price delta as a factor (0.10 = 10 %).')
    always_allow_discharge_limit: Optional[float] = Field(
        None, description='SoC ratio (0-1) above which discharging is always allowed.')
    max_charging_from_grid_limit: Optional[float] = Field(
        None, description='SoC ratio (0-1) up to which grid charging is allowed.')
    min_grid_charge_soc: Optional[float] = Field(
        None, description='Optional SoC ratio (0-1) to preserve before expensive slots.')
    preserve_min_grid_charge_soc: bool = Field(
        ..., description='Whether min_grid_charge_soc counts as reserved energy.')
    production_offset_percent: Optional[float] = Field(
        None, description='Factor applied to the solar forecast (1.0 = unchanged).')
    max_forecast_hours: Optional[float] = Field(
        None, description='Upper bound of the forecast horizon in hours, '
                          'counted from the start of the current slot. '
                          '0 = not limited.')


class PeakShavingConfigModel(BaseModel):
    """ Peak shaving switches and thresholds. """
    enabled: bool = Field(..., description='Whether peak shaving runs at all.')
    time_active: bool = Field(..., description='Target-time rule active.')
    price_active: bool = Field(..., description='Cheap-price rule active.')
    solar_cap_active: bool = Field(..., description='Feed-in limit rule active.')
    allow_full_battery_after: int = Field(
        ..., description='Hour (0-23) the battery should be full by.')
    price_limit: Optional[float] = Field(
        None, description='Cheap-slot threshold in currency/kWh. Null when not'
                          ' set, the price rule is then inactive. Every number,'
                          ' negative ones included, is a real threshold.')
    feed_in_limit_w: Optional[float] = Field(
        None, description='Grid feed-in power limit in W, 0 = off.')


class ConfigOverride(BaseModel):
    """ A parameter whose runtime value differs from the configuration. """
    configured: Optional[Union[bool, int, float]] = Field(
        None, description='Value from the configuration file, in the unit of'
                          ' the field it refers to.')
    effective: Optional[Union[bool, int, float]] = Field(
        None, description='Value in effect now, same unit.')


class Configuration(BaseModel):
    """ Runtime parameters that explain batcontrol's behaviour.

    Built from an explicit allow-list of runtime values. No credential can
    appear here: the endpoint does not read the configuration file at all.
    """
    interval_minutes: int = Field(..., description='Forecast slot width, 15 or 60.')
    timezone: str = Field(..., description='Configured local timezone.')
    currency: str = Field(
        ..., description='ISO 4217 code of all prices (utility.currency),'
                         ' default EUR. A label only, prices are not'
                         ' converted.')
    evaluation_interval_seconds: int = Field(
        ..., description='Nominal seconds between two control cycles.')
    battery_control: BatteryControlConfig = Field(
        ..., description='Price decision parameters.')
    peak_shaving: PeakShavingConfigModel = Field(
        ..., description='Peak shaving configuration.')
    overrides: Dict[str, ConfigOverride] = Field(
        default_factory=dict,
        description='Parameters changed at runtime (MQTT, evcc, grid charge'
                    ' lock, or the loop lowering max_charging_from_grid_limit'
                    ' below always_allow_discharge_limit), keyed by'
                    ' "<section>.<field>". The fields above always show the'
                    ' effective value; empty when nothing is overridden.')
