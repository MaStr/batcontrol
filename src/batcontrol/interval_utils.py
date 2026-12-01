"""
Utility functions for time interval conversions and upsampling.

This module provides functions to convert between different time resolutions
(e.g., hourly or 30-minute to 15-minute intervals) for forecast data.
"""

import logging
from typing import Dict, Iterator, Literal, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)


def require_aware(now) -> None:
    """Reject a naive datetime passed as the evaluation time.

    astimezone() reads a naive datetime as system local time, which is
    not necessarily the configured timezone - slot 0 would silently mean
    another interval. None (read the clock) is fine.
    """
    if now is not None and now.utcoffset() is None:
        raise ValueError('now must be a timezone-aware datetime')


def align_to_interval(timestamp: float, interval_minutes: int) -> float:
    """Align an epoch timestamp down to the start of its interval.

    Forecast slot 0 always starts at the beginning of the interval that
    contains the given timestamp, so every consumer (MQTT, REST API, MCP,
    dashboard) derives the same slot boundaries from the same run time.
    """
    interval_seconds = interval_minutes * 60
    return timestamp - (timestamp % interval_seconds)


def iter_slots(values: Sequence[float], timestamp: float,  # pylint: disable=too-many-arguments
               interval_minutes: int, *, start: int = 0,
               stop: Optional[int] = None
               ) -> Iterator[Tuple[int, float, float, float, float]]:
    """Yield (index, time_start, time_end, value, power) per forecast slot.

    The one place that turns a forecast array into time slots, shared by the
    MQTT forecast topics and the web API. Slot 0 starts at the interval that
    contains `timestamp`; times are epoch seconds. `power` is the average
    power over the slot for a Wh-per-slot value - equal to the value only at
    60 minutes, four times it at 15. Units and rounding stay with the caller.
    Only values[start:stop] is rendered.
    """
    interval_seconds = interval_minutes * 60
    factor = 60 / interval_minutes
    base = align_to_interval(timestamp, interval_minutes)
    stop = len(values) if stop is None else min(stop, len(values))
    for index in range(start, stop):
        value = values[index]
        yield (index, base + index * interval_seconds,
               base + (index + 1) * interval_seconds, value, value * factor)


def upsample_forecast(
    hourly_forecast: Dict[int, float],
    target_resolution: int = 15,
    method: Literal['linear', 'constant'] = 'linear',
    source_resolution: int = 60
) -> Dict[int, float]:
    """
    Convert forecast to finer resolution intervals.

    Args:
        hourly_forecast: Dictionary mapping source interval index to energy value (Wh)
        target_resolution: Target resolution in minutes (currently only 15 supported)
        method: Upsampling method:
            - 'linear': Linear power interpolation between interval midpoints,
              energy preserved per source interval (recommended for solar)
            - 'constant': Equal distribution (recommended for prices/consumption)
        source_resolution: Source resolution in minutes (60 or 30)

    Returns:
        Dictionary mapping interval index to energy value (Wh per interval)

    Note:
        - Input values are Wh per source interval (energy)
        - Output values are Wh per target interval (energy)
        - Linear method interpolates power, then scales each source interval
          back to its exact energy
        - Constant method divides energy equally across intervals
    """
    if target_resolution != 15:
        raise ValueError(
            f"Only 15-minute resolution is currently supported, got {target_resolution}")

    if source_resolution not in (30, 60):
        raise ValueError(
            f"Only 30 or 60 minute source resolution is supported, got {source_resolution}")

    if not hourly_forecast:
        logger.warning("Empty hourly_forecast provided to upsample_forecast")
        return {}

    if method == 'linear':
        return _upsample_linear(hourly_forecast, source_resolution)
    if method == 'constant':
        return _upsample_constant(hourly_forecast, source_resolution)
    raise ValueError(f"Unknown upsampling method: {method}")


def _upsample_linear(
    hourly_forecast: Dict[int, float],
    source_resolution: int = 60
) -> Dict[int, float]:
    """
    Convert Wh forecast to 15-minute intervals with energy-preserving
    linear interpolation.

    Important:
    - Input is Wh per source interval (energy values, 60 or 30 minutes)
    - Output is Wh per 15 minutes
    - The quarters of each source interval always add up to exactly the
      source value, so no energy moves between source intervals

    Method:
    1. Calculate average power per source interval (Wh -> W) and place it
       at the middle of that interval
    2. Interpolate power linearly between these midpoints and sample it at
       the middle of each 15-minute interval. The first and last source
       interval have no outer neighbour; their power is held flat towards
       the outer edge. Missing indices count as 0 Wh.
    3. Scale the quarters of each source interval so that they add up to
       the source value (the linear shape alone does not conserve energy
       at a peak or valley)

    A ramp that starts at a source interval boundary would shift energy by
    half a source interval towards later slots; interpolating between
    midpoints keeps the curve in place.

    Example (60-minute source):
        Hour 0: 1000 Wh -> avg power 1000 W (first hour, flat to the left)
        Hour 1: 2000 Wh -> avg power 2000 W (last hour, flat to the right)

        Power at the quarter midpoints before scaling:
        hour 0: 1000, 1000, 1125, 1375 W
        hour 1: 1625, 1875, 2000, 2000 W

        After scaling to 1000 / 2000 Wh per hour:
        [0..3]: 222.2, 222.2, 250.0, 305.6 Wh   (sum 1000 Wh)
        [4..7]: 433.3, 500.0, 533.3, 533.3 Wh   (sum 2000 Wh)

    Example (30-minute source):
        Bucket 0: 500 Wh -> avg power 1000 W
        Bucket 1: 1000 Wh -> avg power 2000 W

        Power at the quarter midpoints before scaling:
        bucket 0: 1000, 1250 W  -> scaled: 222.2, 277.8 Wh (sum 500 Wh)
        bucket 1: 1750, 2000 W  -> scaled: 466.7, 533.3 Wh (sum 1000 Wh)

    A source interval whose value is zero or negative, or whose
    interpolated shape sums to zero, is distributed evenly instead.
    """
    forecast_15min = {}
    max_idx = max(hourly_forecast.keys())

    # Number of 15-min intervals per source interval (60 -> 4, 30 -> 2)
    steps = source_resolution // 15
    # Wh per source interval -> average power in W (60 -> x1, 30 -> x2)
    power_factor = 60 / source_resolution

    def power(idx: int) -> float:
        return hourly_forecast.get(idx, 0) * power_factor

    for idx in range(max_idx + 1):
        source_wh = hourly_forecast.get(idx, 0)
        current_power = power(idx)
        # Outer edges have no neighbour: hold the power flat there.
        shape = _midpoint_shape(
            power(idx - 1) if idx > 0 else current_power,
            current_power,
            power(idx + 1) if idx < max_idx else current_power,
            steps)
        shape_sum = sum(shape)
        for step in range(steps):
            interval_idx = idx * steps + step
            if source_wh > 0 and shape_sum > 0:
                forecast_15min[interval_idx] = source_wh * shape[step] / shape_sum
            else:
                forecast_15min[interval_idx] = source_wh / steps

    return forecast_15min


def _midpoint_shape(previous_power: float, current_power: float,
                    next_power: float, steps: int) -> list:
    """Interpolated power at the quarter midpoints of one source interval.

    Power is linear between the midpoint of the source interval and the
    midpoints of its neighbours. The offset of each quarter midpoint from
    the source midpoint is in source intervals (-0.375 .. 0.375 for 60 min).
    """
    shape = []
    for step in range(steps):
        offset = (step + 0.5) / steps - 0.5
        neighbour = previous_power if offset < 0 else next_power
        shape.append(current_power + (neighbour - current_power) * abs(offset))
    return shape


def _upsample_constant(
    hourly_forecast: Dict[int, float],
    source_resolution: int = 60
) -> Dict[int, float]:
    """
    Convert forecast to 15-minute intervals with constant distribution.

    Simply divides each source value by the number of 15-minute steps it
    contains (4 for hourly, 2 for 30-minute data). This is appropriate for
    prices or consumption where interpolation doesn't make physical sense.

    Example (60-minute source):
        Hour 0: 1000 Wh -> 250, 250, 250, 250 Wh per 15 min
        Hour 1: 2000 Wh -> 500, 500, 500, 500 Wh per 15 min
    """
    forecast_15min = {}

    steps = source_resolution // 15

    for idx, value in hourly_forecast.items():
        # Distribute equally across the sub-intervals
        step_value = value / steps
        for step in range(steps):
            interval_idx = idx * steps + step
            forecast_15min[interval_idx] = step_value

    return forecast_15min


def downsample_to_hourly(
    data_15min: Dict[int, float],
    source_resolution: int = 15
) -> Dict[int, float]:
    """
    Convert 15- or 30-minute intervals to hourly by summing.

    Args:
        data_15min: Dictionary mapping source interval index to energy value (Wh)
        source_resolution: Source resolution in minutes (15 or 30)

    Returns:
        Dictionary mapping hour index to energy value (Wh per hour)

    Example:
        15-min intervals: {0: 250, 1: 300, 2: 350, 3: 400, 4: 450, ...}
        Hourly: {0: 1300, 1: ..., ...}
                (250 + 300 + 350 + 400 = 1300 Wh for hour 0)

        30-min intervals: {0: 500, 1: 700, 2: 300, 3: 100}
        Hourly: {0: 1200, 1: 400}
    """
    if source_resolution not in (15, 30):
        raise ValueError(
            f"Only 15 or 30 minute source resolution is supported, got {source_resolution}")

    per_hour = 60 // source_resolution

    hourly = {}
    for interval_idx, value in data_15min.items():
        hour = interval_idx // per_hour
        if hour not in hourly:
            hourly[hour] = 0
        hourly[hour] += value
    return hourly


def average_to_hourly(data_15min: Dict[int, float]) -> Dict[int, float]:
    """
    Convert 15-minute intervals to hourly by averaging (for prices).

    Args:
        data_15min: Dictionary mapping 15-min interval index to price value

    Returns:
        Dictionary mapping hour index to average price

    Example:
        15-min prices: {0: 10, 1: 12, 2: 14, 3: 16, 4: 18, ...}
        Hourly avg: {0: 13, 1: ..., ...}
                   ((10 + 12 + 14 + 16) / 4 = 13 for hour 0)
    """
    hourly = {}
    temp_sums = {}
    temp_counts = {}

    for interval_15, value in data_15min.items():
        hour = interval_15 // 4
        if hour not in temp_sums:
            temp_sums[hour] = 0
            temp_counts[hour] = 0
        temp_sums[hour] += value
        temp_counts[hour] += 1

    for hour, sum_value in temp_sums.items():
        hourly[hour] = sum_value / temp_counts[hour]

    return hourly
