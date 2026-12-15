""" Request and response models of the evcc optimizer API

Mirrors evcc-io/optimizer (OptimizationInput / OptimizationResult). Unknown
fields are ignored, like upstream. Optional fields keep upstream's defaults.
Units are part of every numeric field description. The request models are
deliberately strict (no "1" for 1, no true for 1) because upstream validates
against a JSON schema.
"""
from typing import Annotated, Any, Literal, Optional

from pydantic import BaseModel, Field, field_validator, model_validator

CHARGING_STRATEGIES = (
    'none', 'charge_before_export', 'attenuate_demand_peaks',
    'attenuate_feedin_peaks', 'attenuate_grid_peaks')
DISCHARGING_STRATEGIES = ('none', 'discharge_before_import')

# 100 MWh per step, far above any site evcc serves (upstream limit)
MAX_STEP_ENERGY = 1e8

Number = Annotated[float, Field(strict=True, allow_inf_nan=False)]
NonNegative = Annotated[float, Field(strict=True, allow_inf_nan=False, ge=0)]
Share = Annotated[float, Field(strict=True, allow_inf_nan=False, ge=0, le=1)]
StepSeconds = Annotated[float, Field(strict=True, allow_inf_nan=False, gt=0)]
StepEnergy = Annotated[
    float, Field(strict=True, allow_inf_nan=False, le=MAX_STEP_ENERGY)]
StrictBool = Annotated[bool, Field(strict=True)]
StrictInt = Annotated[int, Field(strict=True)]
Index = Annotated[int, Field(strict=True, ge=0)]


class OptimizationStrategy(BaseModel):
    """ Tie-break strategies for cost neutral situations. """
    charging_strategy: Literal[CHARGING_STRATEGIES] = Field(
        'none', description='Strategy for charging where choices are cost'
        ' neutral (unit: none).')
    discharging_strategy: Literal[DISCHARGING_STRATEGIES] = Field(
        'none', description='Strategy for discharging where choices are cost'
        ' neutral (unit: none).')


class GridConfig(BaseModel):
    """ Grid connection limits; an absent key means unlimited. An explicit
    null is rejected, like upstream's JSON schema does. """
    p_max_imp: Number = Field(
        None, description='Maximum grid import power (unit: W).')
    p_max_exp: Number = Field(
        None, description='Maximum grid export power (unit: W).')
    prc_p_exc_imp: Number = Field(
        None, description='Price per W if the import limit is exceeded'
        ' (unit: currency per W).')


class BatteryConfig(BaseModel):  # pylint: disable=too-many-instance-attributes
    """ One battery: a home battery (s_capacity > 0) or a vehicle. """
    charge_from_grid: StrictBool = Field(
        False, description='Battery may be charged from the grid.')
    discharge_to_grid: StrictBool = Field(
        False, description='Battery may discharge to the grid.')
    s_capacity: NonNegative = Field(
        None, description='Capacity at 100 % state of charge (unit: Wh).'
        ' Defaults to s_max when absent.')
    s_min: NonNegative = Field(
        description='Minimum state of charge (unit: Wh).')
    s_max: NonNegative = Field(
        description='Maximum state of charge (unit: Wh).')
    s_initial: NonNegative = Field(
        description='State of charge at the start of the horizon'
        ' (unit: Wh). May lie outside s_min..s_max.')
    p_demand: list[Number] = Field(
        None, description='Minimum charge demand per time step'
        ' (unit: Wh per step). None when absent.')
    s_goal: list[Number] = Field(
        None, description='Goal state of charge at each time step'
        ' (unit: Wh). None when absent.')
    s_cap: list[Number] = Field(
        None, description='Maximum state of charge at each time step where'
        ' below s_max (unit: Wh, 0 for none). None when absent.')
    c_min: NonNegative = Field(
        description='Minimum charge power (unit: W).')
    c_max: NonNegative = Field(
        description='Maximum charge power (unit: W).')
    c_active: StrictBool = Field(
        False, description='Battery is charging at the start of the horizon.')
    d_max: NonNegative = Field(
        description='Maximum discharge power (unit: W).')
    p_a: Number = Field(
        description='Value of stored energy at the end of the horizon'
        ' (unit: currency per Wh).')
    c_priority: StrictInt = Field(
        0, description='Charging and discharging priority, 2 is highest'
        ' (unit: none).')

    @model_validator(mode='after')
    def _default_capacity(self):
        if self.s_capacity is None:
            self.s_capacity = self.s_max
            # The default must not count as sent: an entry without
            # s_capacity is a vehicle (see evopt.solver).
            self.model_fields_set.discard('s_capacity')
        return self


class CircuitConfig(BaseModel):
    """ Circuit limiting the summed charge power of its batteries. """
    p_max: Annotated[float, Field(strict=True, allow_inf_nan=False, gt=0)] = \
        Field(description='Maximum summed charge power of the listed'
              ' batteries (unit: W).')
    batteries: list[Index] = Field(
        min_length=1, description='Indices into batteries of the batteries'
        ' on this circuit (unit: none).')

    @field_validator('batteries')
    @classmethod
    def _unique(cls, value):
        if len(set(value)) != len(value):
            raise ValueError('has non-unique elements')
        return value


class TimeSeries(BaseModel):
    """ Forecast series, one entry per time step. """
    dt: list[StepSeconds] = Field(
        description='Duration of each time step (unit: s).')
    gt: list[StepEnergy] = Field(
        description='Home consumption at each time step'
        ' (unit: Wh per step).')
    ft: list[StepEnergy] = Field(
        description='Solar generation at each time step'
        ' (unit: Wh per step).')
    p_N: list[Number] = Field(
        description='Price of energy taken from the grid at each time step'
        ' (unit: currency per Wh).')
    p_E: list[Number] = Field(
        description='Remuneration for energy fed into the grid at each time'
        ' step (unit: currency per Wh).')


class Uncertainty(BaseModel):
    """ Forecast uncertainty the schedule hedges against. """
    ft_dev: Share = Field(
        0.0, description='Share the solar forecast may fall short of'
        ' (unit: share 0..1).')
    gt_dev: Share = Field(
        0.0, description='Share the demand forecast may be exceeded by'
        ' (unit: share 0..1).')
    budget: NonNegative = Field(
        0.0, description='Number of adverse time steps within a day'
        ' (unit: steps), 0 disables the hedge.')


class OptimizationInput(BaseModel):
    """ Body of POST /optimize/charge-schedule. """
    strategy: OptimizationStrategy = Field(
        default_factory=OptimizationStrategy)
    grid: GridConfig = Field(default_factory=GridConfig)
    batteries: list[BatteryConfig] = Field(
        description='Batteries and vehicles; may be empty.')
    time_series: TimeSeries
    uncertainty: Uncertainty = Field(default_factory=Uncertainty)
    circuits: list[CircuitConfig] = Field(default_factory=list)
    eta_c: Number = Field(
        0.95, description='Charging efficiency (unit: share, 1 = lossless).')
    eta_d: Number = Field(
        0.95, description='Discharging efficiency (unit: share,'
        ' 1 = lossless).')


class BatteryResult(BaseModel):
    """ Schedule of one battery, one entry per time step. """
    charging_power: list[float] = Field(
        default_factory=list,
        description='Charging energy taken from the source side'
        ' (unit: Wh per step).')
    discharging_power: list[float] = Field(
        default_factory=list,
        description='Discharging energy delivered to the load'
        ' (unit: Wh per step).')
    state_of_charge: list[float] = Field(
        default_factory=list,
        description='State of charge at the end of each step (unit: Wh).')


class LimitViolations(BaseModel):
    """ Flags for violated grid limits. """
    grid_import_limit_exceeded: bool = Field(
        False, description='Demand could only be met above the import'
        ' limit.')
    grid_export_limit_hit: bool = Field(
        False, description='Solar yield was reduced by the export limit.')


class OptimizationResult(BaseModel):
    """ Response of POST /optimize/charge-schedule. All keys always set. """
    status: str = Field(
        'Feasible', description='Optimization status (unit: none).')
    objective_value: Optional[float] = Field(
        None, description='Economic benefit (unit: currency).')
    limit_violations: LimitViolations = Field(default_factory=LimitViolations)
    batteries: list[BatteryResult] = Field(default_factory=list)
    grid_import: list[float] = Field(
        default_factory=list,
        description='Energy imported from the grid (unit: Wh per step).')
    grid_export: list[float] = Field(
        default_factory=list,
        description='Energy exported to the grid (unit: Wh per step).')
    flow_direction: list[int] = Field(
        default_factory=list,
        description='1 = export, 0 = import (unit: none).')
    grid_import_overshoot: list[float] = Field(
        default_factory=list,
        description='Import above the power limit (unit: Wh per step).')
    grid_export_overshoot: list[float] = Field(
        default_factory=list,
        description='Export not possible due to the limit'
        ' (unit: Wh per step).')


class ExplainInput(BaseModel):
    """ Body of POST /optimize/explain. """
    req: OptimizationInput
    res: dict[str, Any]
    details: Any = None
    currency: Optional[str] = None
    language: Optional[str] = None


class ExplainFeedbackInput(ExplainInput):
    """ Body of POST /optimize/explain/feedback. """
    explanation: str = Field(strict=True)
    vote: Literal['up', 'down']
    comment: Optional[str] = None
