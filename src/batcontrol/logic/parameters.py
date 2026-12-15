""" Logic parameters - from the configuration to what the logic is given

Turns a configuration into the CommonLogic arguments, the expert attributes
and the CalculationParameters. The single place that parses and defaults
battery_control, battery_control_expert and peak_shaving for the logic, used
by the control loop (core.py) and by the evcc optimizer simulation (evopt/),
so the optimizer simulates what the loop decides.

The one intended difference, the default of max_forecast_hours, is a
parameter of parse_logic_settings(). Keys without an effect on the logic
(production_offset_percent, market_price_refresh_time) are not read here;
the control loop parses them itself.

Nothing here reads the inverter or keeps state: the functions take values and
return values.
"""
import logging
import dataclasses
import types
from typing import Any, Mapping, Optional

from .common import CommonLogic
from .logic import parse_logic_expert_settings
from .logic_interface import CalculationParameters, PeakShavingConfig
from .grid_charge_target import GridChargeTargetConfig
from ..runtime_state import as_number
from ..value_utils import (
    parse_bool_config,
    parse_non_negative_number,
    parse_optional_ratio,
    parse_positive_number,
)

logger = logging.getLogger(__name__)

DEFAULT_LOGIC_TYPE = 'default'
DEFAULT_MAX_CHARGING_FROM_GRID_LIMIT = 0.8
DEFAULT_MIN_PRICE_DIFFERENCE = 0.05
DEFAULT_MIN_PRICE_DIFFERENCE_REL = 0
DEFAULT_ALWAYS_ALLOW_DISCHARGE_LIMIT = 0.9
DEFAULT_MIN_RECHARGE_AMOUNT = 100.0
DEFAULT_CHARGE_RATE_MULTIPLIER = 1.1
DEFAULT_ROUND_PRICE_DIGITS = 4
# 0: unlimited. Maintainer decision: the evcc optimizer looks at the whole
# request by default, unlike the control loop, which passes its own default
# (24 h, core.DEFAULT_MAX_FORECAST_HOURS) to parse_logic_settings().
DEFAULT_MAX_FORECAST_HOURS = 0.0

# Gap the grid charge limit keeps below always_allow_discharge_limit
GRID_CHARGE_LIMIT_GAP = 0.01


@dataclasses.dataclass(frozen=True)
class LogicSettings:  # pylint: disable=too-many-instance-attributes
    """ The logic configuration as parsed from the config file.

    These are the configured values, without any runtime override.
    """
    logic_type: str                        # battery_control.type
    max_charging_from_grid_limit: float    # requested limit, ratio 0..1 (real SoC)
    min_price_difference: float            # EUR/kWh
    min_price_difference_rel: float        # ratio of the price
    min_grid_charge_soc: Optional[float]   # ratio 0..1, None: disabled
    grid_charge_target: GridChargeTargetConfig
    preserve_min_grid_charge_soc: bool
    peak_shaving: PeakShavingConfig
    charge_rate_multiplier: float          # factor
    always_allow_discharge_limit: float    # ratio 0..1 (real SoC)
    min_charge_energy: float               # Wh, battery_control.min_recharge_amount
    round_price_digits: int                # decimal digits of the prices
    max_forecast_hours: float              # h, 0: unlimited
    # Expert attributes set directly on the logic instance (read-only view)
    expert_attributes: Mapping[str, Any]


def expert_section(config: dict) -> dict:
    """ The battery_control_expert section, {} if absent. """
    battery_control_expert = config.get('battery_control_expert', None)
    if (battery_control_expert is not None
            and not isinstance(battery_control_expert, dict)):
        raise ValueError(
            'battery_control_expert must be a mapping of key: value '
            f'settings, got {type(battery_control_expert).__name__}'
        )
    return battery_control_expert or {}


def _parse_charge_rate_multiplier(batconfig: dict,
                                  battery_control_expert: dict,
                                  log: logging.Logger) -> float:
    """ charge_rate_multiplier, from battery_control_expert or the
    deprecated battery_control location. """
    # Only parse/validate whichever location will actually be used, so
    # an invalid deprecated battery_control value never blocks startup
    # when battery_control_expert (which takes priority) is valid.
    legacy_present = 'charge_rate_multiplier' in batconfig
    expert_present = 'charge_rate_multiplier' in battery_control_expert
    if legacy_present:
        if expert_present:
            deprecation_note = (
                'It is ignored because '
                'battery_control_expert.charge_rate_multiplier is '
                'also set.'
            )
        else:
            deprecation_note = 'Using it as a fallback for now.'
        log.warning(
            'battery_control.charge_rate_multiplier is deprecated and '
            'will be removed in a future release; use '
            'battery_control_expert.charge_rate_multiplier instead. %s',
            deprecation_note
        )
    if expert_present:
        return parse_positive_number(
            battery_control_expert['charge_rate_multiplier'],
            'battery_control_expert.charge_rate_multiplier'
        )
    if legacy_present:
        return parse_positive_number(
            batconfig['charge_rate_multiplier'],
            'battery_control.charge_rate_multiplier'
        )
    return DEFAULT_CHARGE_RATE_MULTIPLIER


def parse_logic_settings(
        config: dict, *,
        default_max_forecast_hours: float = DEFAULT_MAX_FORECAST_HOURS,
        log: Optional[logging.Logger] = None) -> LogicSettings:
    """ Parse and validate the logic configuration.

    Raises ValueError naming the key for an invalid value and logs a
    warning for a deprecated or contradicting key. A missing
    battery_control section counts as empty.

    Args:
        config: the configuration, with battery_control,
            battery_control_expert and peak_shaving at the top level.
        default_max_forecast_hours: h, used when
            battery_control_expert.max_forecast_hours is not set.
        log: logger for the warnings, default: this module's. The control
            loop passes its own, so its log lines keep their origin.
    """
    if log is None:
        log = logger
    peak_shaving = PeakShavingConfig.from_config(config)
    batconfig = config.get('battery_control', {})

    logic_type = batconfig.get('type', DEFAULT_LOGIC_TYPE)
    if isinstance(logic_type, str):
        logic_type = logic_type.lower()

    max_charging_from_grid_limit = batconfig.get(
        'max_charging_from_grid_limit', DEFAULT_MAX_CHARGING_FROM_GRID_LIMIT)
    min_grid_charge_soc = parse_optional_ratio(
        batconfig.get('min_grid_charge_soc', None),
        'battery_control.min_grid_charge_soc'
    )
    grid_charge_target = GridChargeTargetConfig.from_battery_control_config(
        batconfig)
    if (min_grid_charge_soc is not None
            and min_grid_charge_soc > max_charging_from_grid_limit):
        log.warning(
            'min_grid_charge_soc (%.2f) is above '
            'max_charging_from_grid_limit (%.2f); grid charging cannot '
            'reach the minimum SoC target. Increase '
            'max_charging_from_grid_limit or lower min_grid_charge_soc.',
            min_grid_charge_soc,
            max_charging_from_grid_limit
        )

    battery_control_expert = expert_section(config)
    # Validate the expert values at startup: an invalid one (e.g. a
    # soften factor of 0) must stop batcontrol here with a message that
    # names the key, not fail later in the middle of a grid recharge
    # calculation. The logic factory applies the same parsed values.
    expert_attributes = parse_logic_expert_settings(battery_control_expert)

    preserve_min_grid_charge_soc = False
    max_forecast_hours = default_max_forecast_hours
    if battery_control_expert:
        if 'preserve_min_grid_charge_soc' in battery_control_expert:
            preserve_min_grid_charge_soc = parse_bool_config(
                battery_control_expert['preserve_min_grid_charge_soc'],
                'battery_control_expert.preserve_min_grid_charge_soc')
        if 'max_forecast_hours' in battery_control_expert:
            max_forecast_hours = parse_non_negative_number(
                battery_control_expert['max_forecast_hours'],
                'battery_control_expert.max_forecast_hours')

    return LogicSettings(
        logic_type=logic_type,
        max_charging_from_grid_limit=max_charging_from_grid_limit,
        min_price_difference=batconfig.get(
            'min_price_difference', DEFAULT_MIN_PRICE_DIFFERENCE),
        min_price_difference_rel=batconfig.get(
            'min_price_difference_rel', DEFAULT_MIN_PRICE_DIFFERENCE_REL),
        min_grid_charge_soc=min_grid_charge_soc,
        grid_charge_target=grid_charge_target,
        preserve_min_grid_charge_soc=preserve_min_grid_charge_soc,
        peak_shaving=peak_shaving,
        charge_rate_multiplier=_parse_charge_rate_multiplier(
            batconfig, battery_control_expert, log),
        always_allow_discharge_limit=batconfig.get(
            'always_allow_discharge_limit',
            DEFAULT_ALWAYS_ALLOW_DISCHARGE_LIMIT),
        min_charge_energy=batconfig.get(
            'min_recharge_amount', DEFAULT_MIN_RECHARGE_AMOUNT),
        round_price_digits=expert_attributes.get(
            'round_price_digits', DEFAULT_ROUND_PRICE_DIGITS),
        max_forecast_hours=max_forecast_hours,
        expert_attributes=types.MappingProxyType(dict(expert_attributes)),
    )


def effective_grid_charge_limit(requested: float,
                                always_allow_discharge_limit: float) -> float:
    """ The grid charge limit in effect for a requested one (ratios 0..1).

    Grid charging has to stop below always_allow_discharge_limit, otherwise
    the battery oscillates between charging and discharging.
    """
    if always_allow_discharge_limit < requested:
        return max(0.0, always_allow_discharge_limit - GRID_CHARGE_LIMIT_GAP)
    return requested


def known_rate(value) -> float:
    """ value in W if it is a real, positive number, else 0.0 (unknown).

    Anything else must not reach the logic as a tiny or bogus rate, because
    the logic would then conclude that later cheap slots cannot deliver
    anything.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    rate = as_number(value, 0.0)
    return rate if rate > 0 else 0.0


def build_calculation_parameters(  # pylint: disable=too-many-arguments
        *,
        max_charging_from_grid_limit: float,
        min_price_difference: float,
        min_price_difference_rel: float,
        max_capacity: float,
        max_grid_charge_rate: float,
        gross_capacity: Optional[float],
        min_grid_charge_soc: Optional[float],
        preserve_min_grid_charge_soc: bool,
        peak_shaving: PeakShavingConfig,
        grid_charge_target: GridChargeTargetConfig,
) -> CalculationParameters:
    """ The CalculationParameters of one calculation.

    Args:
        max_charging_from_grid_limit: limit in effect, ratio (real SoC).
        min_price_difference: EUR/kWh.
        min_price_difference_rel: ratio of the price.
        max_capacity: Wh, capacity reduced by MAX_SOC.
        max_grid_charge_rate: W, 0 if unknown.
        gross_capacity: Wh at 100 % SoC, None if unknown.
        min_grid_charge_soc: ratio or None.
        preserve_min_grid_charge_soc: expert switch.
        peak_shaving: the peak shaving configuration.
        grid_charge_target: the grid charge target strategy.
    """
    return CalculationParameters(
        max_charging_from_grid_limit,
        min_price_difference,
        min_price_difference_rel,
        max_capacity,
        # Lets the logic check whether a later cheap slot can deliver the
        # required energy at all. 0 (unknown) keeps the logic from
        # relying on it.
        max_grid_charge_rate=max_grid_charge_rate,
        # always_allow_discharge_limit is a real SoC and refers to the
        # capacity at 100 % SoC, not to max_capacity.
        gross_capacity=gross_capacity,
        min_grid_charge_soc=min_grid_charge_soc,
        preserve_min_grid_charge_soc=preserve_min_grid_charge_soc,
        peak_shaving=peak_shaving,
        grid_charge_target=grid_charge_target,
    )


def calculation_parameters_from_settings(
        settings: LogicSettings, *, max_capacity: float = 0.0,
        gross_capacity: Optional[float] = None,
        max_grid_charge_rate: float = 0.0) -> CalculationParameters:
    """ CalculationParameters from the configured values alone.

    Without runtime overrides: the grid charge limit in effect is derived
    from the configured always_allow_discharge_limit, as the control loop
    does at the start of its first cycle.
    """
    return build_calculation_parameters(
        max_charging_from_grid_limit=effective_grid_charge_limit(
            settings.max_charging_from_grid_limit,
            settings.always_allow_discharge_limit),
        min_price_difference=settings.min_price_difference,
        min_price_difference_rel=settings.min_price_difference_rel,
        max_capacity=max_capacity,
        max_grid_charge_rate=known_rate(max_grid_charge_rate),
        gross_capacity=gross_capacity,
        min_grid_charge_soc=settings.min_grid_charge_soc,
        preserve_min_grid_charge_soc=settings.preserve_min_grid_charge_soc,
        peak_shaving=settings.peak_shaving,
        grid_charge_target=settings.grid_charge_target,
    )


def new_common_logic(*, charge_rate_multiplier: float,
                     always_allow_discharge_limit: float,
                     max_capacity: float,
                     min_charge_energy: float) -> CommonLogic:
    """ A private CommonLogic that is NOT the process-wide singleton.

    For logic runs outside the control loop: changing it never affects the
    control loop, and it never creates or touches the singleton.
    """
    common = CommonLogic.__new__(CommonLogic)
    common.initialize(charge_rate_multiplier,
                      always_allow_discharge_limit,
                      max_capacity,
                      min_charge_energy)
    return common
