""" Logic context of the evcc optimizer simulation

Everything a simulation needs to run the batcontrol logic besides the
request itself: the logic type, the time zone, the calculation parameters,
the values of the CommonLogic and the optimizer settings that replace what
batcontrol would otherwise know from its inverter and its evcc connection.
It is built once from evcc_optimizer.yaml (``EvoptConfig.logic_context``).

``make_isolated_logic`` builds a logic instance from a context that uses a
private CommonLogic, so a simulation never changes the process-wide
singleton.
"""
import dataclasses
import datetime
import threading
import types
from typing import Any, Mapping, Optional

from ..logic.common import CommonLogic
from ..logic.default import DefaultLogic
from ..logic.next import NextLogic
from ..logic.logic_interface import CalculationParameters, LogicInterface
from ..logic.parameters import (
    LogicSettings,
    calculation_parameters_from_settings,
    known_rate,
    new_common_logic,
)

# Slot length of the simulation in minutes (internal 900 s slots)
EVOPT_INTERVAL_MINUTES = 15

_LOGIC_CLASSES = {
    'default': DefaultLogic,
    'next': NextLogic,
}

# Serialises the creation of isolated logic instances, see
# make_isolated_logic.
_CREATE_LOCK = threading.Lock()


@dataclasses.dataclass(frozen=True)
class LogicContext:  # pylint: disable=too-many-instance-attributes
    """ Everything the simulation needs besides the request. Immutable.

    calculation_parameters is a template: the simulation replaces the
    capacities per request with dataclasses.replace and never mutates it.
    """
    logic_type: str                    # battery_control.type
    timezone: datetime.tzinfo          # configured time zone
    interval_minutes: int              # slot length, always 15 inside evopt
    calculation_parameters: CalculationParameters
    always_allow_discharge_limit: float  # ratio 0..1 (real SoC)
    charge_rate_multiplier: float      # factor on the grid charge rate
    min_charge_energy: float           # Wh, minimum grid recharge amount
    expert_attributes: Mapping[str, Any]  # set on the logic instance
    max_forecast_hours: float          # h, caps the lookahead, 0: unlimited
    max_grid_charge_rate_w: float      # W, 0: the request's c_max
    block_battery_while_charging: bool  # no discharge while a vehicle charges
    ignore_charge_from_grid: bool = False  # grid charging despite evcc's flag

    @classmethod
    def from_settings(
            cls, settings: LogicSettings,
            timezone: datetime.tzinfo, *,
            max_grid_charge_rate_w: float = 0.0,
            block_battery_while_charging: bool = False,
            ignore_charge_from_grid: bool = False,
    ) -> 'LogicContext':
        """ Context from parsed settings.

        The capacities of the parameter template are 0: the simulation
        takes them from the request.
        """
        return cls(
            logic_type=settings.logic_type,
            timezone=timezone,
            interval_minutes=EVOPT_INTERVAL_MINUTES,
            calculation_parameters=calculation_parameters_from_settings(
                settings, max_grid_charge_rate=max_grid_charge_rate_w),
            always_allow_discharge_limit=settings.always_allow_discharge_limit,
            charge_rate_multiplier=settings.charge_rate_multiplier,
            min_charge_energy=settings.min_charge_energy,
            expert_attributes=_frozen_mapping(settings.expert_attributes),
            max_forecast_hours=settings.max_forecast_hours,
            max_grid_charge_rate_w=known_rate(max_grid_charge_rate_w),
            block_battery_while_charging=bool(block_battery_while_charging),
            ignore_charge_from_grid=bool(ignore_charge_from_grid),
        )


def _frozen_mapping(mapping: Mapping[str, Any]) -> Mapping[str, Any]:
    """ Read-only copy of a mapping. """
    return types.MappingProxyType(dict(mapping))


def make_isolated_logic(
        context: LogicContext,
        calculation_parameters: Optional[CalculationParameters] = None,
        *, always_allow_discharge_limit: Optional[float] = None,
) -> LogicInterface:
    """ A logic instance for one simulation, isolated from any other.

    Its ``common`` is a private CommonLogic configured from the context, so
    set_calculation_parameters() and anything the simulation changes on it
    (e.g. always_allow_discharge_limit) never reach the process-wide
    singleton. The expert attributes are applied like Logic.create_logic
    does. The instance can be reused for successive calculate() calls.

    Args:
        context: the logic context.
        calculation_parameters: parameters to set, default: the context's
            template.
        always_allow_discharge_limit: overrides the context's value on the
            private CommonLogic (ratio 0..1).

    Raises RuntimeError for an unknown logic type, like the factory.
    """
    logic_class = _LOGIC_CLASSES.get(context.logic_type)
    if logic_class is None:
        raise RuntimeError(
            f'[Logic] Unknown logic type "{context.logic_type}" '
            'specified in configuration')
    if calculation_parameters is None:
        calculation_parameters = context.calculation_parameters
    if always_allow_discharge_limit is None:
        always_allow_discharge_limit = context.always_allow_discharge_limit

    with _CREATE_LOCK:
        # The logic constructor fetches the singleton and creates it with
        # hardcoded defaults if nobody did yet. Undo exactly
        # that creation, so a later CommonLogic.get_instance(config values)
        # is not silently ignored. An existing singleton is never touched.
        # pylint: disable=protected-access
        existed = CommonLogic._instance is not None
        logic = logic_class(context.timezone,
                            interval_minutes=context.interval_minutes)
        if not existed and CommonLogic._instance is logic.common:
            CommonLogic._instance = None
        # pylint: enable=protected-access

    logic.common = new_common_logic(
        charge_rate_multiplier=context.charge_rate_multiplier,
        always_allow_discharge_limit=always_allow_discharge_limit,
        max_capacity=calculation_parameters.max_capacity,
        min_charge_energy=context.min_charge_energy,
    )
    for attribute, value in context.expert_attributes.items():
        setattr(logic, attribute, value)
    logic.set_calculation_parameters(calculation_parameters)
    return logic
