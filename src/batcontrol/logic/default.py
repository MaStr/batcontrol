"""DefaultLogic - battery control logic for Batcontrol.

This module provides the DefaultLogic class with the price-based core
logic: it evaluates whether the battery is allowed to discharge, how much
energy has to be recharged from the grid to cover upcoming high-price
slots, and at which rate that recharge happens.

On top of that it runs two optional post-processing steps, both gated on
``peak_shaving.enabled``:

* Peak shaving manages the PV battery charging rate so the battery fills
  up gradually, reaching full capacity by a configurable target hour
  (``allow_full_battery_after``). This prevents the battery from being
  full too early in the day, avoiding excessive feed-in during midday PV
  peak hours.
* The solar limit (``solar_cap``) rule caps/floors the PV charge rate
  around a predicted feed-in limit clip window so the clipped energy is
  absorbed by the battery instead of being curtailed.

Usage:
    Select via ``type: default`` in the battery_control config section.
    ``type: next`` is a silent alias, see :py:mod:`batcontrol.logic.next`.
"""
import datetime
import logging
from typing import NamedTuple, Optional, List, Tuple, Union

import numpy as np

from .logic_interface import LogicInterface
from .logic_interface import CalculationParameters, CalculationInput
from .logic_interface import CalculationOutput, InverterControlSettings
from .cheaper_slot_shortfall import CheaperSlotShortfall
from .common import CommonLogic, extend_to_grid_charge_window
from .decision_records import (
    discharge_always_allowed,
    discharge_evaluated,
    grid_recharge_charge,
    grid_recharge_idle,
)
from .decision_trace import Decision, DecisionTrace, Outcome, Reason
from .grid_charge_target import (
    apply_grid_charge_target_to_recharge,
    apply_grid_charge_target_to_reserve,
)
from . import solar_limit

# Minimum remaining time in hours to prevent division by very small numbers
# when calculating charge rates. This constant serves as a safety threshold:
# - Prevents extremely high charge rates at the end of intervals
# - Ensures charge rate calculations remain within reasonable bounds
# - 1 minute (1/60 hour) is chosen as it allows adequate time for the inverter
#   to respond while preventing numerical instability in the calculation
MIN_REMAINING_TIME_HOURS = 1.0 / 60.0  # 1 minute expressed in hours

logger = logging.getLogger(__name__)


class ReserveBehindCheaperSlots(NamedTuple):
    """Result of DefaultLogic._reserve_behind_cheaper_slots."""
    energy: float           # Wh to keep for the slots behind the window
    charge_capacity: float  # Wh the cheaper slots before them can recharge
    slots: List[int]        # the more expensive slots that cause the reserve


class DefaultLogic(LogicInterface):
    """ Default logic class for Batcontrol. """

    def __init__(self, timezone: datetime.timezone = datetime.timezone.utc,
                 interval_minutes: int = 60,
                 common: Optional[CommonLogic] = None):
        self.calculation_parameters = None
        self.calculation_output = None
        self.inverter_control_settings = None
        self.decision_trace = DecisionTrace()
        self.round_price_digits = 4  # Default rounding for prices
        self.soften_price_difference_on_charging = False
        self.soften_price_difference_on_charging_factor = 5.0  # Default factor
        # Spread grid charging over all following slots that are not more
        # expensive than the current slot plus the soften margin, see
        # _charge_window_price_tolerance (only effective with soften enabled)
        self.spread_grid_charge_over_charge_window = True
        # End of the recharge evaluation window (exclusive), set by
        # _get_required_recharge_energy
        self.recharge_window_end = 1
        self.timezone = timezone
        self.interval_minutes = interval_minutes
        # set_calculation_parameters() writes the capacities into it. The
        # control loop shares the singleton; the schedule simulation passes
        # a private copy, so it never writes the loop's state from its
        # thread (schedule_simulation.py).
        self.common = common if common is not None else CommonLogic.get_instance()

    def set_round_price_digits(self, digits: int):
        """ Set the number of digits to round prices to """
        self.round_price_digits = digits

    def set_soften_price_difference_on_charging(self, soften: bool, factor: float = 5):
        """ Set if the price difference should be softened on charging """
        self.soften_price_difference_on_charging = soften
        self.soften_price_difference_on_charging_factor = factor

    def set_calculation_parameters(self, parameters: CalculationParameters):
        """ Set the calculation parameters for the logic """
        self.calculation_parameters = parameters
        self.common.max_capacity = parameters.max_capacity
        self.common.gross_capacity = parameters.gross_capacity

    def set_timezone(self, timezone: datetime.timezone):
        """ Set the timezone for the logic calculations """
        self.timezone = timezone

    def calculate(self, input_data: CalculationInput,
                  calc_timestamp: Optional[datetime.datetime] = None) -> bool:
        """ Calculate the inverter control settings based on the input data """

        logger.debug("Calculating inverter control settings...")

        if calc_timestamp is None:
            calc_timestamp = datetime.datetime.now().astimezone(self.timezone)

        self.decision_trace = DecisionTrace(timestamp=calc_timestamp)
        self.calculation_output = CalculationOutput(
            reserved_energy=0.0,
            required_recharge_energy=0.0,
            min_dynamic_price_difference=0.0,
            effective_min_grid_charge_soc=(
                self.calculation_parameters.min_grid_charge_soc
            )
        )

        self.inverter_control_settings = self.calculate_inverter_mode(
            input_data,
            calc_timestamp
        )
        return True

    def get_calculation_output(self) -> CalculationOutput:
        """ Get the calculation output from the last calculation """
        return self.calculation_output

    def get_inverter_control_settings(self) -> InverterControlSettings:
        """ Get the inverter control settings from the last calculation """
        return self.inverter_control_settings

    def get_decision_trace(self) -> DecisionTrace:
        """ Get the decision steps recorded during the last calculation """
        return self.decision_trace

    # ------------------------------------------------------------------ #
    #  Main control logic                                                 #
    # ------------------------------------------------------------------ #

    def calculate_inverter_mode(self, calc_input: CalculationInput,
                                calc_timestamp: Optional[datetime.datetime] = None
                                ) -> InverterControlSettings:
        """ Main control logic for battery control """
        # default settings
        inverter_control_settings = InverterControlSettings(
            allow_discharge=False,
            charge_from_grid=False,
            charge_rate=0,
            limit_battery_charge_rate=-1
        )

        if self.calculation_output is None:
            logger.error("Calculation output is not set. Please call calculate() first.")
            raise ValueError("Calculation output is not set. Please call calculate() first.")

        prices = calc_input.prices
        # ensure availability of data: truncate once, all rules use the same horizon
        net_consumption = calc_input.consumption - calc_input.production
        net_consumption = net_consumption[:len(prices)]

        if calc_timestamp is None:
            calc_timestamp = datetime.datetime.now().astimezone(self.timezone)

        if self._is_discharge_allowed(calc_input, net_consumption, prices, calc_timestamp):
            inverter_control_settings.allow_discharge = True
            inverter_control_settings.limit_battery_charge_rate = -1 # no limit

        else:  # discharge not allowed
            logger.debug('Discharging is NOT allowed')
            inverter_control_settings.allow_discharge = False
            charging_limit_percent = self.calculation_parameters.max_charging_from_grid_limit * 100
            charge_limit_capacity = self._grid_charge_limit_energy()
            is_charging_possible = calc_input.stored_energy < charge_limit_capacity

            # Defaults to 0, only calculate if charging is possible
            required_recharge_energy = 0
            high_price_slots: List[int] = []
            high_price_energy_demand = 0.0
            recharge_energy_before_minimum = 0.0
            window_end_slot = 0
            deferrable_energy = 0.0
            battery_room = 0.0
            allowed_charging_energy = 0.0

            logger.debug('Charging allowed: %s', is_charging_possible)
            if is_charging_possible:
                logger.debug('Charging is allowed, because SOC is below %.0f%%',
                             charging_limit_percent
                             )
                (required_recharge_energy, high_price_slots,
                 high_price_energy_demand, recharge_energy_before_minimum,
                 window_end_slot, deferrable_energy, battery_room
                 ) = self._get_required_recharge_energy(
                    calc_input,
                    net_consumption,
                    prices
                )
            else:
                logger.debug('Charging is NOT allowed, because SOC is above %.0f%%',
                             charging_limit_percent
                             )

            if required_recharge_energy > 0:
                allowed_charging_energy = charge_limit_capacity - calc_input.stored_energy
                if required_recharge_energy > allowed_charging_energy:
                    required_recharge_energy = allowed_charging_energy
                    logger.debug(
                        'Required recharge energy limited by max. charging limit to %0.1f Wh',
                        required_recharge_energy
                    )
                logger.info(
                    'Get additional energy via grid: %0.1f Wh',
                    required_recharge_energy
                )
            elif required_recharge_energy == 0 and is_charging_possible:
                logger.debug(
                    'No additional energy required or possible price found.')

            # charge if battery capacity available and more stored energy is required
            if is_charging_possible and required_recharge_energy > 0:
                # Calculate remaining time in current interval to determine charge rate
                # The charge rate must be sufficient to reach target energy before the
                # current price interval (or the charging window) ends, while staying
                # within safe operating limits
                remaining_time = self._remaining_interval_hours(calc_timestamp)

                if self.spread_grid_charge_over_charge_window:
                    remaining_time = extend_to_grid_charge_window(
                        remaining_time, prices, self.recharge_window_end,
                        self.interval_minutes,
                        price_tolerance=self._charge_window_price_tolerance())

                # Calculate required charge rate: energy needed / time available
                charge_rate = required_recharge_energy / remaining_time

                charge_rate = self.common.calculate_charge_rate(charge_rate)

                self.decision_trace.add(grid_recharge_charge(
                    calc_input, self.calculation_output,
                    recharge_energy=required_recharge_energy,
                    allowed_charging_energy=allowed_charging_energy,
                    remaining_time=remaining_time,
                    charge_rate=charge_rate,
                    high_price_slots=high_price_slots,
                    high_price_energy_demand=high_price_energy_demand,
                    recharge_window_end=window_end_slot,
                    deferrable_energy=deferrable_energy,
                    battery_room=battery_room,
                    max_grid_charge_rate=(
                        self.calculation_parameters.max_grid_charge_rate),
                    interval_minutes=self.interval_minutes), logger)

                inverter_control_settings.charge_from_grid = True
                inverter_control_settings.charge_rate = charge_rate
            else:
                # keep current charge level. recharge if solar surplus available
                inverter_control_settings.allow_discharge = False
                self.decision_trace.add(grid_recharge_idle(
                    calc_input, self.calculation_output,
                    is_charging_possible=is_charging_possible,
                    charge_limit_capacity=charge_limit_capacity,
                    required_recharge_energy=required_recharge_energy,
                    high_price_slots=high_price_slots,
                    high_price_energy_demand=high_price_energy_demand,
                    recharge_energy_before_minimum=recharge_energy_before_minimum,
                    interval_minutes=self.interval_minutes),
                    logger)

        # Hook for subclasses that charge differently from the grid
        # (default_max_charge); DefaultLogic leaves the settings as they are.
        inverter_control_settings = self._apply_grid_charge_strategy(
            inverter_control_settings, calc_input, net_consumption, prices,
            calc_timestamp)

        # ----- Peak Shaving Post-Processing ----- #
        if self.calculation_parameters.peak_shaving.enabled:
            inverter_control_settings = self._apply_peak_shaving(
                inverter_control_settings, calc_input, calc_timestamp)
            inverter_control_settings = self._apply_solar_limit(
                inverter_control_settings, calc_input, calc_timestamp)

        return inverter_control_settings

    def _apply_grid_charge_strategy(  # pylint: disable=unused-argument,too-many-arguments,too-many-positional-arguments
            self, settings: InverterControlSettings,
            calc_input: CalculationInput,
            net_consumption: np.ndarray,
            prices: Union[np.ndarray, dict],
            calc_timestamp: datetime.datetime) -> InverterControlSettings:
        """Adjust the result of the discharge and grid recharge rules
        before peak shaving runs. DefaultLogic charges only what the
        high price slots need and returns the settings unchanged; see
        :py:class:`batcontrol.logic.default_max_charge.DefaultMaxChargeLogic`.
        """
        return settings

    # ------------------------------------------------------------------ #
    #  Shared helpers                                                     #
    # ------------------------------------------------------------------ #

    def _remaining_interval_hours(self, calc_timestamp: datetime.datetime) -> float:
        """Return the remaining time (in hours) within the current interval.

        For 15-minute resolution this is the time until the next quarter-hour
        boundary; for 60-minute resolution the time until the next full hour.
        Floored at ``MIN_REMAINING_TIME_HOURS`` to avoid division by very
        small numbers (and the resulting unreasonably high charge rates) when
        called close to an interval boundary.
        """
        current_minute = calc_timestamp.minute
        current_second = calc_timestamp.second

        if self.interval_minutes == 15:
            # For 15-minute intervals: find start of current interval
            # (0, 15, 30, or 45) and calculate the time remaining until the
            # next interval boundary
            current_interval_start = (current_minute // 15) * 15
            remaining_minutes = (current_interval_start + 15
                                 - current_minute - current_second / 60)
        else:  # 60 minutes
            # For 60-minute intervals: calculate time remaining until next hour
            # Note: interval_minutes is validated in core.py (must be 15 or 60)
            remaining_minutes = 60 - current_minute - current_second / 60

        # Convert remaining time to hours for charge rate calculation
        remaining_time = remaining_minutes / 60

        # Apply minimum time threshold to prevent extreme charge rates.
        # Near the end of an interval (e.g., at XX:59:59), the remaining time
        # approaches zero, which would cause charge_rate = energy / time to
        # spike to unrealistic values. MIN_REMAINING_TIME_HOURS ensures we
        # never divide by less than 1 minute, keeping charge rates within
        # practical bounds.
        return max(remaining_time, MIN_REMAINING_TIME_HOURS)

    # ------------------------------------------------------------------ #
    #  Peak Shaving                                                       #
    # ------------------------------------------------------------------ #

    def _trace_skip(self, decision: str, reason: str, **inputs) -> None:
        """Record that a post-processing rule did not run. The rules keep
        their own log statements, so the trace steps are not logged."""
        self.decision_trace.step(decision, Outcome.SKIPPED, reason, **inputs)

    def _apply_peak_shaving(self, settings: InverterControlSettings,
                            calc_input: CalculationInput,
                            calc_timestamp: datetime.datetime
                            ) -> InverterControlSettings:
        """Limit PV charge rate based on the active peak shaving switches.

        Switch behaviour (peak_shaving.time_active / peak_shaving.price_active):
          time_active  - spread remaining capacity until allow_full_battery_after
          price_active - reserve capacity for upcoming cheap-price PV slots;
                         inside cheap window, spread if surplus > free capacity
          both active  - both limits computed, stricter one wins

        Skipped when:
        - price_active and price_limit is not configured, and time_active is
          also not active (no other component to fall back to)
        - No PV production right now (nighttime)
        - Past allow_full_battery_after hour (both components)
        - Battery in always_allow_discharge region (high SOC)
        - Force-charge from grid active (MODE -1)
        - Discharge not allowed (battery preserved for high-price hours)

        If both time_active and price_active are set but price_limit is
        None, falls back to time-only behaviour (the time component does
        not require price_limit).

        Note: evcc checks (charging, connected+pv mode) are handled in
              core.py, not here. The solar_cap rule is a separate
              post-processing step, see :py:meth:`_apply_solar_limit`.
        """
        time_active = self.calculation_parameters.peak_shaving.time_active
        price_active = self.calculation_parameters.peak_shaving.price_active
        price_limit = self.calculation_parameters.peak_shaving.price_limit

        # Price component needs price_limit configured.
        # If time_active is also off: skip entirely (no other component to
        # fall back to). If time_active is on: fall back to time-only
        # behaviour. The user is informed once at config-load time by
        # PeakShavingConfig, so this path stays at debug level to avoid
        # per-cycle log spam.
        if price_active and price_limit is None:
            if not time_active:
                logger.debug('[PeakShaving] Skipped: price_limit not '
                             'configured and price_active is the only '
                             'active component')
                self._trace_skip(Decision.PEAK_SHAVING, Reason.PRICE_LIMIT_MISSING)
                return settings
            logger.debug('[PeakShaving] price_limit not configured; '
                         'using time-only component')
            price_active = False

        # No production right now: skip
        if calc_input.production[0] <= 0:
            self._trace_skip(Decision.PEAK_SHAVING, Reason.NO_PV_PRODUCTION)
            return settings

        # Past target hour: skip (applies to all modes)
        full_battery_after = self.calculation_parameters.peak_shaving.allow_full_battery_after
        if calc_timestamp.hour >= full_battery_after:
            self._trace_skip(Decision.PEAK_SHAVING, Reason.PAST_FULL_BATTERY_HOUR,
                             allow_full_battery_after=full_battery_after)
            return settings

        # In always_allow_discharge region: skip
        if self.common.is_discharge_always_allowed_capacity(calc_input.stored_energy):
            logger.debug('[PeakShaving] Skipped: battery in always_allow_discharge region')
            self._trace_skip(Decision.PEAK_SHAVING,
                             Reason.ALWAYS_ALLOW_DISCHARGE_REGION)
            return settings

        # Force charge takes priority over peak shaving
        if settings.charge_from_grid:
            logger.debug('[PeakShaving] Skipped: force_charge (MODE -1) active, '
                           'grid charging takes priority')
            self._trace_skip(Decision.PEAK_SHAVING, Reason.FORCE_CHARGE_ACTIVE)
            return settings

        # Battery preserved for high-price hours -- don't limit PV charging
        if not settings.allow_discharge:
            logger.debug('[PeakShaving] Skipped: discharge not allowed, '
                         'battery preserved for high-price hours')
            self._trace_skip(Decision.PEAK_SHAVING, Reason.DISCHARGE_NOT_ALLOWED)
            return settings

        # Compute limits according to the active switches
        price_limit_w = -1
        time_limit_w = -1

        if price_active:
            price_limit_w = self._calculate_peak_shaving_charge_limit_price_based(
                calc_input, calc_timestamp)
        if time_active:
            time_limit_w = self._calculate_peak_shaving_charge_limit(calc_input, calc_timestamp)

        candidates = [v for v in (price_limit_w, time_limit_w) if v >= 0]
        if not candidates:
            logger.debug('[PeakShaving] Evaluated: no limit needed')
            self.decision_trace.step(
                Decision.PEAK_SHAVING, Outcome.NOT_NEEDED,
                Reason.NO_LIMIT_NEEDED,
                time_active=time_active, price_active=price_active)
            return settings

        charge_limit = min(candidates)

        # Below the minimum charge rate: block PV charging (0 W) instead of
        # raising it; the limit is recomputed every cycle and releases once
        # the computed value reaches the minimum.
        computed_limit_w = charge_limit
        charge_limit = self.common.block_below_min_pv_charge_rate(charge_limit)

        # Apply charge rate limit (keep more restrictive if one already exists)
        if settings.limit_battery_charge_rate < 0:
            settings.limit_battery_charge_rate = charge_limit
        else:
            settings.limit_battery_charge_rate = min(
                settings.limit_battery_charge_rate, charge_limit)

        # Note: allow_discharge is already True here (checked above).
        # The limit_battery_charge_rate mode in the inverter layer requires
        # allow_discharge=True to work correctly.

        active_components = ','.join(
            name for name, active in
            (('time', time_active), ('price', price_active)) if active
        ) or 'none'
        logger.info('[PeakShaving] active=%s, PV limit: %d W '
                    '(price-based=%s W, time-based=%s W, full by %d:00)',
                    active_components, settings.limit_battery_charge_rate,
                    price_limit_w if price_limit_w >= 0 else 'off',
                    time_limit_w if time_limit_w >= 0 else 'off',
                    self.calculation_parameters.peak_shaving.allow_full_battery_after)
        self.decision_trace.step(
            Decision.PEAK_SHAVING, Outcome.LIMIT_SET, Reason.PV_CHARGE_LIMITED,
            decisive=True,
            active_components=active_components,
            final_limit_w=settings.limit_battery_charge_rate,
            computed_limit_w=computed_limit_w,
            blocked_below_min_rate=(computed_limit_w > 0 and charge_limit == 0),
            price_limit_w=price_limit_w if price_limit_w >= 0 else None,
            time_limit_w=time_limit_w if time_limit_w >= 0 else None,
            allow_full_battery_after=(
                self.calculation_parameters.peak_shaving.allow_full_battery_after))

        return settings

    def _apply_solar_limit(self, settings: InverterControlSettings,
                           calc_input: CalculationInput,
                           calc_timestamp: datetime.datetime
                           ) -> InverterControlSettings:
        """Apply the solar_cap rule (feed-in limit clip absorption).

        See docs/development/solar-limit-evaluation.md for the algorithm and
        the priority rule between rule flavours. In short: this rule emits a
        reservation cap ahead of the predicted clip window and a floor
        (minimum permitted charge rate) plus capacity-preserving cap inside
        it, so the existing time/price peak-shaving caps do not cause
        curtailment. The floor overrides every cap (``final = max(floor,
        min(caps))``) because a cap below the floor destroys energy.

        Gated on peak_shaving.enabled (checked by the caller),
        peak_shaving.solar_cap_active and a configured feed_in_limit_w > 0.

        Deliberately smaller skip list than :py:meth:`_apply_peak_shaving`:
        this rule must still act at high SoC (always_allow_discharge region)
        and past allow_full_battery_after -- the clip window physically
        outlasts the target hour. Skipped only when:
        - No PV production right now (nighttime)
        - Force-charge from grid active (MODE -1)
        - Discharge not allowed (inverter charges surplus unrestricted there
          anyway)
        """
        peak_shaving = self.calculation_parameters.peak_shaving
        if not peak_shaving.solar_cap_active or peak_shaving.feed_in_limit_w <= 0:
            return settings

        if calc_input.production[0] <= 0:
            self._trace_skip(Decision.SOLAR_LIMIT, Reason.NO_PV_PRODUCTION)
            return settings

        if settings.charge_from_grid:
            logger.debug('[SolarLimit] Skipped: force_charge (MODE -1) active, '
                         'grid charging takes priority')
            self._trace_skip(Decision.SOLAR_LIMIT, Reason.FORCE_CHARGE_ACTIVE)
            return settings

        if not settings.allow_discharge:
            logger.debug('[SolarLimit] Skipped: discharge not allowed, '
                         'inverter charges surplus unrestricted')
            self._trace_skip(Decision.SOLAR_LIMIT, Reason.DISCHARGE_NOT_ALLOWED)
            return settings

        interval_h = self.interval_minutes / 60.0
        slot0_hours = self._remaining_interval_hours(calc_timestamp)

        floor_w, cap_w = solar_limit.compute_solar_limit(
            calc_input.production,
            calc_input.consumption,
            peak_shaving.feed_in_limit_w,
            interval_h,
            calc_input.free_capacity,
            self.common.max_capacity,
            headroom=peak_shaving.feed_in_limit_headroom,
            slot0_hours=slot0_hours,
        )

        if floor_w == 0 and cap_w < 0:
            logger.debug('[SolarLimit] Evaluated: no clip predicted, '
                         'no limit needed')
            self.decision_trace.step(
                Decision.SOLAR_LIMIT, Outcome.NOT_NEEDED,
                Reason.NO_CLIP_PREDICTED,
                feed_in_limit_w=peak_shaving.feed_in_limit_w)
            return settings

        previous_limit_w = settings.limit_battery_charge_rate
        final_w = solar_limit.merge_limits(
            floor_w, [previous_limit_w, cap_w])

        if final_w > 0:
            final_w = self.common.enforce_min_pv_charge_rate(final_w)

        settings.limit_battery_charge_rate = final_w

        logger.info('[SolarLimit] floor=%d W, cap=%s W, final PV limit=%s W '
                    '(feed_in_limit=%.0f W)',
                    floor_w,
                    cap_w if cap_w >= 0 else 'off',
                    final_w if final_w >= 0 else 'off',
                    peak_shaving.feed_in_limit_w)
        limit_set = final_w >= 0
        self.decision_trace.step(
            Decision.SOLAR_LIMIT,
            Outcome.LIMIT_SET if limit_set else Outcome.NOT_NEEDED,
            Reason.CLIP_ABSORPTION_LIMIT if limit_set else Reason.NO_LIMIT_NEEDED,
            # Only decisive if this rule changed the limit. The merge can
            # also end up at the limit an earlier rule (peak shaving) set.
            decisive=limit_set and final_w != previous_limit_w,
            floor_w=floor_w,
            cap_w=cap_w if cap_w >= 0 else None,
            final_limit_w=final_w if limit_set else None,
            previous_limit_w=previous_limit_w if previous_limit_w >= 0 else None,
            feed_in_limit_w=peak_shaving.feed_in_limit_w)

        return settings

    def _calculate_peak_shaving_charge_limit_price_based(
            self, calc_input: CalculationInput,
            calc_timestamp: datetime.datetime) -> int:
        """Reserve battery free capacity for upcoming cheap-price PV slots.

        Only slots within the production window are considered as cheap slots.
        The production window ends at the first slot (from slot 1) whose average
        power is below 50 W (see solar_limit.find_production_window_end);
        beyond that there is no PV generation so no capacity needs to be
        reserved.

        When currently inside a cheap window (first cheap slot == 0):
          If total PV surplus in the window exceeds free capacity, spread
          the free capacity over the cheap slots that have a PV surplus, in
          proportion to time (slot 0 counts with its remaining fraction, the
          others in full), so the battery fills gradually rather than
          hitting 100% in the first slot.
          If surplus <= free capacity no limit is needed.

        When before the cheap window:
          1. Sum PV surplus during cheap slots -> target_reserve_wh.
          2. additional_allowed = free_capacity - target_reserve_wh.
          3. If additional_allowed <= 0: block PV charging (return 0).
          4. Spread additional_allowed evenly over the time until the window
             starts (slot 0 counts with its remaining fraction).

        Returns:
            int: charge rate limit in W, or -1 if no limit needed.
        """
        price_limit = self.calculation_parameters.peak_shaving.price_limit
        prices = calc_input.prices
        interval_hours = self.interval_minutes / 60.0
        # The inverter can report a SoC above max_soc, which makes the free
        # capacity negative. Treat that as a full battery: with a surplus
        # ahead the rule then blocks PV charging (0 W), like the time rule.
        free_capacity = max(calc_input.free_capacity, 0)

        # Note: production/consumption are already Wh energy per slot (see
        # forecastsolar/baseclass.py), not average power -- surplus sums
        # below must NOT be scaled by interval_hours again. interval_hours
        # is only needed to convert a Wh/slot rate back to an average W.

        # Limit cheap-slot search to the production window.
        # The production window ends at the first slot (from slot 1) below 50 W average power;
        # beyond that there is no PV generation and no need to reserve capacity.
        production_end = solar_limit.find_production_window_end(
            calc_input.production, interval_hours, len(prices))

        cheap_slots = [i for i in range(min(len(prices), production_end))
                       if prices[i] is not None and prices[i] <= price_limit]
        if not cheap_slots:
            return -1  # No cheap slots in the production window

        first_cheap_slot = cheap_slots[0]

        # -- Currently inside cheap window -------------------------------- #
        if first_cheap_slot == 0:
            total_cheap_surplus_wh = 0.0
            surplus_slots = []
            for i in cheap_slots:
                if i < len(calc_input.production) and i < len(calc_input.consumption):
                    surplus = (float(calc_input.production[i])
                               - float(calc_input.consumption[i]))
                    if surplus > 0:
                        total_cheap_surplus_wh += surplus
                        surplus_slots.append(i)

            if total_cheap_surplus_wh <= free_capacity:
                return -1  # Battery can absorb everything, no limit needed

            # Surplus exceeds free capacity: spread over the cheap slots that
            # have a surplus, in proportion to time. Slot 0 is only partly
            # left (core.py scales its forecast by the remaining time), the
            # other slots count in full.
            covered_hours = 0.0
            for i in surplus_slots:
                if i == 0:
                    covered_hours += self._remaining_interval_hours(calc_timestamp)
                else:
                    covered_hours += interval_hours
            charge_rate_w = free_capacity / covered_hours
            logger.debug(
                '[PeakShaving] In cheap window: surplus %.0f Wh > free %.0f Wh, '
                'spreading over %d slots (%.2f h) -> %d W',
                total_cheap_surplus_wh, free_capacity,
                len(surplus_slots), covered_hours, int(charge_rate_w))
            return int(charge_rate_w)

        # -- Before cheap window: reserve capacity for it ----------------- #
        total_cheap_surplus_wh = 0.0
        for i in cheap_slots:
            if i < len(calc_input.production) and i < len(calc_input.consumption):
                surplus = float(calc_input.production[i]) - float(calc_input.consumption[i])
                if surplus > 0:
                    total_cheap_surplus_wh += surplus

        if total_cheap_surplus_wh <= 0:
            return -1  # No PV surplus expected during cheap slots

        # Reserve capacity (capped at full battery capacity)
        target_reserve_wh = min(total_cheap_surplus_wh, self.common.max_capacity)

        additional_charging_allowed = free_capacity - target_reserve_wh

        if additional_charging_allowed <= 0:
            logger.debug(
                '[PeakShaving] Price-based: battery too full for cheap-window '
                'reserve (free=%.0f Wh, reserve=%.0f Wh), blocking PV charge',
                free_capacity, target_reserve_wh)
            return 0

        # Spread allowed charging evenly over the time before the cheap
        # window. Slot 0 is only partly left, the other slots count in full.
        hours_until_window = (self._remaining_interval_hours(calc_timestamp)
                              + (first_cheap_slot - 1) * interval_hours)
        charge_rate_w = additional_charging_allowed / hours_until_window

        logger.debug(
            '[PeakShaving] Price-based: cheap window at slot %d (in %.2f h), '
            'reserve=%.0f Wh, allowed=%.0f Wh -> %d W',
            first_cheap_slot, hours_until_window, target_reserve_wh,
            additional_charging_allowed, int(charge_rate_w))

        return int(charge_rate_w)

    def _calculate_peak_shaving_charge_limit(self, calc_input: CalculationInput,
                                             calc_timestamp: datetime.datetime) -> int:
        """Calculate PV charge rate limit (counter-linear ramp) to fill battery by target hour.

        The allowed charge rate *increases* linearly as the target hour
        approaches: slot k (k=0 = now, k=n-1 = last slot before target) is
        allowed (k+1) times the rate of the current slot. The current slot
        gets the lowest rate, the last slot the highest.

        The rate of the current slot is the lowest one that still fills the
        battery by the target hour according to the forecast. A slot can
        only take what its PV surplus delivers, so with the rate R of the
        current slot the battery receives

            sum over k of min(surplus_k, R * (k+1) * hours_k)

        and R is chosen so that this equals the free capacity. hours_k is
        the slot length; for slot 0 it is the time left in it (core.py
        scales its forecast the same way).

        As long as every slot has more surplus than the ramp gives it, this
        is the plain ramp: at the start of a slot
        R = 2 * free_capacity / (n*(n+1)) / interval_hours. Where the
        surplus of a slot falls short (typically the last slots before the
        target, when PV is already declining), the missing energy is moved
        to the other slots and R rises accordingly. Spreading by time alone
        would leave the battery short of full at the target hour.

        Returns:
            int: charge rate limit in W, or -1 if no limit needed.
        """
        slot_start = calc_timestamp.replace(
            minute=(calc_timestamp.minute // self.interval_minutes) * self.interval_minutes,
            second=0, microsecond=0
        )
        target_time = calc_timestamp.replace(
            hour=self.calculation_parameters.peak_shaving.allow_full_battery_after,
            minute=0, second=0, microsecond=0
        )

        if target_time <= slot_start:
            return -1  # Past target hour, no limit

        slots_remaining = int(
            (target_time - slot_start).total_seconds() / (self.interval_minutes * 60)
        )
        slots_remaining = min(slots_remaining, len(calc_input.production))

        if slots_remaining <= 0:
            return -1

        # Calculate PV surplus per slot (only count positive surplus).
        # production/consumption are already Wh energy per slot (see
        # forecastsolar/baseclass.py), not average power, so no further
        # interval_hours scaling is needed to sum them into an energy total.
        pv_surplus = (calc_input.production[:slots_remaining]
                      - calc_input.consumption[:slots_remaining])
        pv_surplus = np.clip(pv_surplus, 0, None)  # Only positive surplus counts

        # Sum expected PV surplus energy (Wh) over remaining slots
        interval_hours = self.interval_minutes / 60.0
        expected_surplus_wh = float(np.sum(pv_surplus))

        free_capacity = calc_input.free_capacity

        if expected_surplus_wh <= free_capacity:
            return -1  # PV surplus won't fill battery early, no limit needed

        if free_capacity <= 0:
            return 0  # Battery is full, block PV charging

        # Energy slot k takes per W of current-slot rate: (k+1) * hours_k.
        # Slot 0 is only partly left, the other slots count in full.
        wh_per_watt = np.arange(1, slots_remaining + 1) * interval_hours
        wh_per_watt[0] = self._remaining_interval_hours(calc_timestamp)

        charge_rate_w = self._lowest_rate_filling_capacity(
            pv_surplus, wh_per_watt, free_capacity)

        return int(charge_rate_w)

    @staticmethod
    def _lowest_rate_filling_capacity(surplus_wh: np.ndarray,
                                      wh_per_watt: np.ndarray,
                                      capacity_wh: float) -> float:
        """Lowest rate R with sum(min(surplus_k, R * wh_per_watt_k)) == capacity.

        The sum grows with R until every slot is limited by its surplus, so
        the caller has to make sure that sum(surplus_wh) > capacity_wh.

        Slots are taken in the order in which a rising R runs into their
        surplus. Those already limited contribute their surplus; the
        remaining capacity is spread over the others. The first rate that
        does not exceed the next slot's own limit is the answer.
        """
        saturation_rate = surplus_wh / wh_per_watt
        order = np.argsort(saturation_rate)
        remaining_capacity = float(capacity_wh)
        remaining_wh_per_watt = float(np.sum(wh_per_watt))
        for k in order:
            rate = remaining_capacity / remaining_wh_per_watt
            if rate <= saturation_rate[k]:
                return rate
            remaining_capacity -= float(surplus_wh[k])
            remaining_wh_per_watt -= float(wh_per_watt[k])
        # Not reached while sum(surplus_wh) > capacity_wh.
        return float(saturation_rate[order[-1]])

    # ------------------------------------------------------------------ #
    #  Discharge evaluation                                               #
    # ------------------------------------------------------------------ #

    def _is_discharge_allowed(self, calc_input: CalculationInput,
                                    net_consumption: np.ndarray,
                                    prices: Union[np.ndarray, dict],
                                    calc_timestamp: Optional[datetime.datetime] = None) -> bool:
        """ Evaluate if the battery is allowed to discharge

            - Check if battery is above always_allow_discharge_limit
            - Calculate required energy to shift toward high price hours
            - Check if discharge is blocked by external source

            return: bool
        """
        if calc_timestamp is None:
            calc_timestamp = datetime.datetime.now().astimezone(self.timezone)

        if self.common.is_discharge_always_allowed_capacity(calc_input.stored_energy):
            self.decision_trace.add(discharge_always_allowed(
                calc_input, self.common.get_always_allow_discharge_limit(),
                self.common.get_always_allow_discharge_energy()),
                logger)
            return True

        current_price = prices[0]

        min_dynamic_price_difference = self._calculate_min_dynamic_price_difference(
            current_price)

        self.calculation_output.min_dynamic_price_difference = min_dynamic_price_difference

        # relevant time range : until next recharge possibility
        horizon = min(len(net_consumption), len(prices))
        recharge_price = current_price-min_dynamic_price_difference
        cheaper_price_slot = self._find_slot_at_or_below(
            prices, horizon, recharge_price)
        cheaper_price = None
        max_slots = horizon
        if cheaper_price_slot is not None:
            cheaper_price = prices[cheaper_price_slot]
            max_slots = cheaper_price_slot

        # distribute remaining energy
        consumption = np.array(net_consumption)
        consumption[consumption < 0] = 0

        production = -np.array(net_consumption)
        production[production < 0] = 0

        # Energy for the more expensive slots before the next recharge
        # possibility ...
        higher_price_slots, reserved_storage = self._reserve_until_cheaper_slot(
            prices, consumption, production, max_slots)
        window_reserve = reserved_storage
        # ... plus what the cheaper slots cannot recharge for the more
        # expensive slots behind them.
        behind = self._reserve_behind_cheaper_slots(
            prices, consumption, production, range(max_slots, horizon),
            recharge_price, self._grid_chargeable_energy(calc_input))

        # The grid-charge SoC target is tied to a reserve inside the window,
        # the part behind the cheaper slots does not activate it.
        min_grid_charge_soc_active = (
            self.calculation_parameters.preserve_min_grid_charge_soc
            and reserved_storage > 0
            and self._has_grid_charge_soc_price_signal(
                consumption,
                prices,
                max_slots,
                current_price,
                min_dynamic_price_difference
            )
        )
        min_soc_energy = max(
            0.0,
            calc_input.stored_energy - calc_input.stored_usable_energy,
        )
        reserve_target = apply_grid_charge_target_to_reserve(
            config=self.calculation_parameters.grid_charge_target,
            reserved_energy=reserved_storage,
            min_soc_energy=min_soc_energy,
            configured_min_grid_charge_soc=(
                self.calculation_parameters.min_grid_charge_soc),
            soc_capacity=self.common.get_soc_capacity(),
            max_charging_from_grid_limit=self._grid_charge_limit_ratio(),
            active=min_grid_charge_soc_active,
        )
        reserved_storage = reserve_target.energy
        if behind.energy > 0:
            reserved_storage = max(
                reserved_storage, window_reserve + behind.energy)
        self.calculation_output.effective_min_grid_charge_soc = (
            reserve_target.effective_soc
        )

        self.calculation_output.reserved_energy = reserved_storage

        discharge_allowed = calc_input.stored_usable_energy > reserved_storage
        # higher_price_slots/cheaper_price_slot are relative slot indices
        # (e.g. "slot 2"), not clock times -- interval_minutes lets a
        # consumer turn one into an actual time span.
        self.decision_trace.add(discharge_evaluated(
            discharge_allowed, calc_input, self.calculation_output,
            evaluation_slots=max_slots,
            higher_price_slots=higher_price_slots,
            cheaper_price_slot=cheaper_price_slot,
            cheaper_price=cheaper_price,
            reserve_behind_cheaper_slot=behind.energy,
            cheaper_slots_charge_capacity=behind.charge_capacity,
            higher_price_slots_behind=behind.slots,
            interval_minutes=self.interval_minutes), logger)

        return discharge_allowed

    @staticmethod
    def _find_slot_at_or_below(prices: Union[np.ndarray, dict], horizon: int,
                               price_limit: float) -> Optional[int]:
        """Return the first future slot priced at or below ``price_limit``,
        None if there is none within ``horizon``."""
        for slot in range(1, horizon):
            if prices[slot] <= price_limit:
                return slot
        return None

    @staticmethod
    def _demand_after_earlier_production(slot: int, consumption: np.ndarray,
                                         production: np.ndarray,
                                         first_slot: int = 0) -> float:
        """Net consumption of ``slot`` that PV surplus of earlier slots
        (``first_slot`` and later) does not cover, in Wh. The surplus used
        is taken out of ``production``, latest slot first, so it is not
        credited twice.

        The surplus is credited in full, even beyond the free capacity:
        energy discharged now makes room for PV that would otherwise be
        exported, the battery ends up full either way.
        """
        required_energy = consumption[slot]
        for prod_slot in range(slot - 1, first_slot - 1, -1):
            if required_energy == 0:
                break
            used = min(production[prod_slot], required_energy)
            production[prod_slot] -= used
            required_energy -= used
        return required_energy

    def _reserve_until_cheaper_slot(self, prices: Union[np.ndarray, dict],
                                    consumption: np.ndarray,
                                    production: np.ndarray,
                                    window_end: int) -> Tuple[List[int], float]:
        """Energy to keep for the slots before ``window_end`` that are more
        expensive than the current one.

        return: (higher_price_slots, reserved_energy) -- relative slot
            indices in ascending order, energy in Wh.
        """
        current_price = prices[0]
        # !!! different formula compared to detect relevant slots
        higher_price_slots = [slot for slot in range(window_end)
                              if prices[slot] > current_price]
        reserved_energy = 0
        # start with latest slot
        for slot in reversed(higher_price_slots):
            if consumption[slot] == 0:
                continue
            reserved_energy += self._demand_after_earlier_production(
                slot, consumption, production)
        return higher_price_slots, reserved_energy

    def _grid_chargeable_energy(self, calc_input: CalculationInput) -> float:
        """Usable energy in Wh the battery holds once it is charged from the
        grid up to ``max_charging_from_grid_limit``, starting empty. More
        than this cannot be recharged in cheaper slots, however many there
        are."""
        min_soc_energy = max(
            0.0, calc_input.stored_energy - calc_input.stored_usable_energy)
        return self._grid_charge_limit_energy() - min_soc_energy

    def _grid_charge_limit_energy(self) -> float:
        """Stored energy in Wh at ``max_charging_from_grid_limit``.

        The limit is a real SoC (see CommonLogic.get_soc_capacity), so it
        does not move with MAX_SOC. The battery cannot be charged beyond
        MAX_SOC, which bounds it."""
        return min(
            self.common.get_soc_capacity()
            * self.calculation_parameters.max_charging_from_grid_limit,
            self.calculation_parameters.max_capacity)

    def _grid_charge_limit_ratio(self) -> float:
        """``max_charging_from_grid_limit`` as a real SoC ratio, bounded
        by MAX_SOC like :py:meth:`_grid_charge_limit_energy`."""
        soc_capacity = self.common.get_soc_capacity()
        if soc_capacity <= 0:
            return self.calculation_parameters.max_charging_from_grid_limit
        return self._grid_charge_limit_energy() / soc_capacity

    def _reserve_behind_cheaper_slots(self, prices: Union[np.ndarray, dict],  # pylint: disable=too-many-arguments,too-many-positional-arguments
                                      consumption: np.ndarray,
                                      production: np.ndarray,
                                      slots_behind: range,
                                      recharge_price: float,
                                      grid_chargeable_energy: float
                                      ) -> ReserveBehindCheaperSlots:
        """Energy to keep for more expensive slots behind the reserve
        window, because the cheaper slots in between are too short to
        recharge it.

        The reserve window ends at the first slot at or below
        ``recharge_price``: the battery can be recharged there. That only
        holds for what the inverter is able to charge in those slots. Walking
        over ``slots_behind``, every slot at or below ``recharge_price``
        adds charge capacity, every slot above the current price adds
        demand; the largest gap between the two has to be in the battery
        already, limited to the room the battery has left on top of what
        the cheaper slots charge (see CheaperSlotShortfall).

        With 60-minute slots one cheap slot often recharges more than the
        demand behind it and nothing is added; a 15-minute slot is short, so
        this is where it matters. Without a known ``max_grid_charge_rate`` a
        cheaper slot is assumed to recharge any amount and nothing is added.

        The grid recharge rule (_get_required_recharge_energy) runs the same
        balance with its own slot classes: there a slot has to be more
        expensive by the minimum price difference to count as demand, while
        any slot that is not more expensive than now adds capacity. That
        asymmetry is intended, the reserve is the cautious side (see the
        table in cheaper_slot_shortfall.py).

        Known simplification: the capacity of a cheaper slot is not reduced
        by demand that is only expensive seen from that slot's own price.
        """
        slot_charge_capacity = self._deferrable_energy_per_slot()
        if slot_charge_capacity <= 0:
            return ReserveBehindCheaperSlots(0.0, 0.0, [])

        current_price = prices[0]
        shortfall = CheaperSlotShortfall(
            slot_charge_capacity, grid_chargeable_energy)
        demand_slots = []
        slots = []
        for slot in slots_behind:
            if prices[slot] <= recharge_price:
                if not shortfall.add_cheaper_slot():
                    break
            elif prices[slot] > current_price:
                demand_slots.append(slot)
                if shortfall.add_demand(self._demand_after_earlier_production(
                        slot, consumption, production)):
                    slots = list(demand_slots)
        return ReserveBehindCheaperSlots(
            shortfall.energy, shortfall.charge_capacity_at_shortfall, slots)

    @staticmethod
    def _has_grid_charge_soc_price_signal(consumption: np.ndarray,
                                          prices: Union[np.ndarray, dict],
                                          max_slots: int,
                                          current_price: float,
                                          min_dynamic_price_difference: float) -> bool:
        """Return True when a future price justifies preserving a grid-charge SoC target."""
        for slot in range(max_slots):
            future_price = prices[slot]
            if (consumption[slot] > 0
                    and future_price > current_price + min_dynamic_price_difference):
                return True
        return False

    # ------------------------------------------------------------------ #
    #  Recharge energy calculation                                        #
    # ------------------------------------------------------------------ #

    def _deferrable_energy_per_slot(self) -> float:
        """Energy in Wh one full later slot can charge from the grid.

        The charge rate requested from the inverter is the required energy
        per time multiplied by ``charge_rate_multiplier`` and capped at
        ``max_grid_charge_rate``, so a slot charging at the cap accounts for
        ``max_grid_charge_rate / charge_rate_multiplier`` W of the planned
        energy.

        A multiplier below 1 is a valid setting and lowers the requested
        rate as usual, but it is not used to raise the capacity here: the
        inverter cannot charge more than ``max_grid_charge_rate``, and an
        overestimated capacity would defer charging for too long. The
        capacity is therefore ``max_grid_charge_rate /
        max(charge_rate_multiplier, 1)``.

        Returns 0 if the maximum grid charge rate is unknown.
        """
        max_rate = self.calculation_parameters.max_grid_charge_rate
        if max_rate is None or max_rate <= 0:
            return 0.0
        max_rate = max_rate / max(self.common.charge_rate_multiplier, 1.0)
        return max_rate * self.interval_minutes / 60.0

    def _get_required_recharge_energy(  # pylint: disable=too-many-locals,too-many-branches,too-many-statements
            self, calc_input: CalculationInput, net_consumption: np.ndarray,
            prices: Union[np.ndarray, dict]
            ) -> Tuple[float, List[int], float, float, int, float, float]:
        """ Calculate the required energy to shift toward high price slots.

            The recharge evaluation window ends at the first slot that is
            not more expensive than the current one: charging is deferred to
            that slot, the demand of the high price slots behind it is its
            business. That only works if the later slots can deliver the
            energy. With a known ``max_grid_charge_rate`` the high price
            slots behind the window are therefore evaluated as well, and the
            part of their demand that the cheaper slots in between cannot
            charge at the maximum rate has to be charged now:

                required = max over high price slots h of
                           (demand up to h) - (charge capacity of the slots
                                               before h that end the window)

            Inside the window there are no such slots, so the result is
            never below the demand of the window itself. Without a known
            maximum rate only the window is evaluated. Behind the window
            the result is limited to the room the battery has left on top
            of what the cheaper slots charge, and the walk stops once that
            room is used up: nothing charged now can add to a full battery
            (see CheaperSlotShortfall, shared with the discharge reserve).

            Known simplification: a cheaper slot may need part of its
            capacity for demand that is not "high price" seen from the
            current price (the threshold moves with the price). That demand
            is not subtracted from the capacity here.

            return: (recharge_energy, high_price_slots, high_price_energy_demand,
                      recharge_energy_before_minimum, window_end,
                      deferrable_energy, battery_room) --
                recharge_energy/high_price_energy_demand/
                recharge_energy_before_minimum/deferrable_energy/
                battery_room in Wh,
                high_price_slots/window_end relative slot indices.
                recharge_energy_before_minimum is the amount right before
                the minimum-charge-amount check below; > 0 there (but still
                zeroed into recharge_energy) means a real, if small, demand
                existed -- as opposed to stored energy already covering it.
                deferrable_energy is the part of high_price_energy_demand
                that later cheaper slots are able to charge; > 0 means the
                recharge is only needed because those slots are too short
                for the whole demand. battery_room is the room the
                battery has left on top of what those slots charge, if that
                room limits the amount, otherwise 0. All passed on to the
                grid_recharge_charge/grid_recharge_idle decision record.
         """
        current_price = prices[0]
        horizon = len(net_consumption)
        max_slot = horizon
        consumption = np.array(net_consumption)
        consumption[consumption < 0] = 0

        production = -np.array(net_consumption)
        production[production < 0] = 0
        min_price_difference = self.calculation_parameters.min_price_difference
        min_dynamic_price_difference = self._calculate_min_dynamic_price_difference(
            current_price)

        # A slot at or below this price ends the evaluation window: charging
        # is deferred to it. Soften the price difference to avoid too early
        # charging.
        if self.soften_price_difference_on_charging:
            deferral_price = current_price-min_price_difference / \
                self.soften_price_difference_on_charging_factor
        else:
            deferral_price = current_price

        # evaluation period until price is first time lower then current price
        for slot in range(1, horizon):
            if prices[slot] <= deferral_price:
                max_slot = slot
                break

        self.recharge_window_end = max_slot

        # Without a known maximum grid charge rate a later cheap slot is
        # assumed to deliver any amount, so nothing behind the window counts.
        slot_charge_capacity = self._deferrable_energy_per_slot()
        plan_end = horizon if slot_charge_capacity > 0 else max_slot

        # Walk the slots starting with the nearest one. High price slots add
        # to the demand, slots that end the window add charge capacity for
        # the demand behind them. Inside the window there is no such slot
        # yet, so the demand there counts in full.
        # The slot classes differ from the ones of the discharge reserve on
        # purpose (see the table in cheaper_slot_shortfall.py): charging
        # from the grid only pays off above the minimum price difference,
        # and every slot that is not more expensive is a reason to wait.
        high_price = current_price+min_dynamic_price_difference
        shortfall = CheaperSlotShortfall(
            slot_charge_capacity, self._grid_chargeable_energy(calc_input))
        seen_high_price_slots = []
        window_high_price_count = 0
        binding_high_price_count = 0
        # Charge capacity of the cheaper slots before the first high price
        # slot, see the grid-charge target below.
        capacity_before_first_high = 0.0
        for slot in range(plan_end):
            future_price = prices[slot]
            if future_price > high_price:
                if not seen_high_price_slots:
                    capacity_before_first_high = shortfall.charge_capacity
                seen_high_price_slots.append(slot)
                if slot < max_slot:
                    window_high_price_count = len(seen_high_price_slots)
                # Demand left after the PV surplus of earlier slots. Slot 0
                # is left out on purpose: while charging from the grid, PV
                # of the current slot only replaces grid power within the
                # charge rate, it does not add energy on top.
                if shortfall.add_demand(self._demand_after_earlier_production(
                        slot, consumption, production, first_slot=1)):
                    binding_high_price_count = len(seen_high_price_slots)
            elif slot >= 1 and future_price <= deferral_price:
                if not shortfall.add_cheaper_slot():
                    break
        required_energy = shortfall.energy
        high_price_energy_demand = shortfall.demand_at_shortfall
        deferrable_energy = shortfall.charge_capacity_at_shortfall

        # The slots of the window, plus the ones behind it that cause the
        # recharge if later cheaper slots cannot deliver their demand.
        high_price_slots = seen_high_price_slots[
            :max(window_high_price_count, binding_high_price_count)]

        if required_energy > 0.0:
            recharge_energy = required_energy-calc_input.stored_usable_energy
            # high_price_slots/required_energy are ported into the
            # grid_recharge_charge decision record below; stored_usable_energy
            # and recharge_energy are already on that record too, this is
            # just a plain debug trace, not a [Rule] entry.
            logger.debug(
                "Stored usable Energy: %0.1f , Recharge Energy: %0.1f Wh",
                calc_input.stored_usable_energy,
                recharge_energy
            )
        else:
            # No comparison with stored energy happens in this branch --
            # ported into the trace via grid_recharge_idle's
            # high_price_energy_demand, which is 0 here.
            logger.debug(
                "No high-price energy demand found in the evaluation window.")
            recharge_energy = 0.0

        if required_energy == 0.0:
            self.calculation_output.required_recharge_energy = recharge_energy
            return (recharge_energy, high_price_slots, required_energy,
                   recharge_energy, max_slot, 0.0, 0.0)

        recharge_target = apply_grid_charge_target_to_recharge(
            config=self.calculation_parameters.grid_charge_target,
            recharge_energy=recharge_energy,
            required_energy=high_price_energy_demand,
            stored_energy=calc_input.stored_energy,
            configured_min_grid_charge_soc=(
                self.calculation_parameters.min_grid_charge_soc),
            soc_capacity=self.common.get_soc_capacity(),
            max_charging_from_grid_limit=self._grid_charge_limit_ratio(),
        )
        # The target SoC has to be reached before the first high price slot.
        # If the window holds none, the cheaper slots before the first one
        # can still charge towards the target, so only the part they cannot
        # deliver is added now. Inside the window that capacity is 0.
        target_increase = recharge_target.energy - recharge_energy
        if target_increase > 0:
            recharge_energy += max(
                0.0, target_increase - capacity_before_first_high)
        self.calculation_output.effective_min_grid_charge_soc = (
            recharge_target.effective_soc
        )

        free_capacity = calc_input.free_capacity

        if recharge_energy > free_capacity:
            recharge_energy = free_capacity
            logger.debug(
                "Recharge limited by free capacity: %0.1f Wh", recharge_energy)

        # Negative: stored energy already covers the demand. Reported as 0.
        recharge_energy_before_minimum = max(0.0, recharge_energy)
        if not self.common.is_charging_above_minimum(recharge_energy):
            recharge_energy = 0.0
        else:
            # We are adding that minimum charge energy here, so that we are not stuck
            #   between limits. The result must still fit into the battery.
            recharge_energy = min(
                recharge_energy + self.common.min_charge_energy, free_capacity)

        self.calculation_output.required_recharge_energy = recharge_energy
        return (recharge_energy, high_price_slots, high_price_energy_demand,
               recharge_energy_before_minimum, max_slot, deferrable_energy,
               shortfall.battery_room_at_shortfall)

    def _charge_window_price_tolerance(self) -> float:
        """ Price (EUR/kWh) a following slot may be above the current price
        and still belong to the grid charging window.

        This is the soften margin min_price_difference /
        soften_price_difference_on_charging_factor, the same margin that
        _get_required_recharge_energy applies to cheaper slots: a slot that
        is cheaper by less than the margin does not end the evaluation
        window, so a slot that is more expensive by less than the margin
        does not end the charging window either. Without soften the
        margin is 0, the charging window is then empty anyway because the
        evaluation window ends at the next slot that is not more expensive.
        """
        if not self.soften_price_difference_on_charging:
            return 0.0
        return (self.calculation_parameters.min_price_difference /
                self.soften_price_difference_on_charging_factor)

    def _calculate_min_dynamic_price_difference(self, price: float) -> float:
        """ Calculate the dynamic limit for the current price """
        return round(
            max(self.calculation_parameters.min_price_difference,
                self.calculation_parameters.min_price_difference_rel * abs(price)),
            self.round_price_digits
        )
