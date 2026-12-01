"""Tests for interval_utils module.

These tests cover upsampling and downsampling of forecast data between hourly and 15-minute intervals.

"""
import pytest
from batcontrol.interval_utils import (
    upsample_forecast,
    downsample_to_hourly,
    average_to_hourly,
    _upsample_linear,
    _upsample_constant
)


def _source_sums(result, steps):
    """Sum 15-min values back to their source interval index."""
    sums = {}
    for idx, value in result.items():
        sums[idx // steps] = sums.get(idx // steps, 0) + value
    return sums


def _centroid(values, width):
    """Energy-weighted centre of a profile, in hours from its start."""
    total = sum(values.values())
    return sum((idx + 0.5) * width * v for idx, v in values.items()) / total


class TestUpsampleLinear:
    """Tests for linear upsampling of forecast data."""

    def test_simple_linear_interpolation(self):
        """Test interpolation between hour midpoints, scaled per hour."""
        hourly = {
            0: 1000,  # Hour 0: 1000 Wh
            1: 2000,  # Hour 1: 2000 Wh
        }

        result = _upsample_linear(hourly)

        # Power at quarter midpoints: 1000, 1000, 1125, 1375 | 1625, 1875,
        # 2000, 2000 W, then each hour scaled to its own energy.
        expected = [2000 / 9, 2000 / 9, 250, 2750 / 9,
                    1300 / 3, 500, 1600 / 3, 1600 / 3]
        assert len(result) == 8
        for idx, value in enumerate(expected):
            assert result[idx] == pytest.approx(value, rel=1e-9)
        # Rising ramp: quarters increase monotonically
        assert all(result[i] <= result[i + 1] for i in range(7))

    def test_constant_power(self):
        """Test upsampling when power is constant."""
        hourly = {
            0: 1000,
            1: 1000,
            2: 1000,
        }

        result = _upsample_linear(hourly)

        # All quarters should be equal (1000W * 0.25h = 250 Wh)
        for i in range(12):  # 3 hours * 4 quarters
            assert result[i] == pytest.approx(250, rel=0.01)

    def test_zero_values(self):
        """A zero hour stays zero, the following hour keeps its energy."""
        hourly = {
            0: 0,
            1: 1000,
        }

        result = _upsample_linear(hourly)

        for i in range(4):
            assert result[i] == 0
        assert sum(result[i] for i in range(4, 8)) == pytest.approx(1000)
        # Ramp up from the dark hour
        assert result[4] < result[5] < result[6]

    def test_energy_conservation(self):
        """Regression R-A23: each hour keeps exactly its source energy."""
        hourly = {
            0: 1000,
            1: 1500,
            2: 2000,
        }

        result = _upsample_linear(hourly)

        sums = _source_sums(result, 4)
        assert sums[0] == pytest.approx(1000, rel=1e-9)
        assert sums[1] == pytest.approx(1500, rel=1e-9)
        assert sums[2] == pytest.approx(2000, rel=1e-9)

    @pytest.mark.parametrize('hourly', [
        {0: 1000, 1: 2000},
        {0: 0, 1: 0, 2: 300, 3: 1800, 4: 4200, 5: 5100, 6: 3900, 7: 1500,
         8: 200, 9: 0, 10: 0},
        {0: 5000, 1: 0, 2: 5000},
        {0: 0, 1: 2500, 2: 0},
        {0: 750},
        {0: 100, 2: 900},  # gap at index 1 counts as 0 Wh
        {0: 0, 1: 0, 2: 0},
    ])
    @pytest.mark.parametrize('source_resolution', [60, 30])
    def test_energy_preserved_per_source_slot(self, hourly, source_resolution):
        """Regression R-A23: no energy moves between source intervals."""
        steps = source_resolution // 15

        result = _upsample_linear(hourly, source_resolution)

        assert len(result) == (max(hourly) + 1) * steps
        assert all(v >= 0 for v in result.values())
        sums = _source_sums(result, steps)
        for idx in range(max(hourly) + 1):
            assert sums[idx] == pytest.approx(hourly.get(idx, 0), abs=1e-9)

    def test_single_slot_is_flat(self):
        """A single source interval has no neighbours: equal quarters."""
        result = _upsample_linear({0: 1000})
        assert result == {0: 250, 1: 250, 2: 250, 3: 250}

    def test_centroid_not_shifted(self):
        """Regression R-A23: the solar curve must not move half an hour late.

        The old ramp from the start of each hour put the energy-weighted
        centre of a symmetric day curve about 0.4 h too late.
        """
        hourly = {0: 0, 1: 200, 2: 1500, 3: 3500, 4: 5000, 5: 3500,
                  6: 1500, 7: 200, 8: 0}

        result = _upsample_linear(hourly)

        assert _centroid(result, 0.25) == pytest.approx(
            _centroid(hourly, 1.0), abs=1e-9)
        # Symmetric input -> symmetric output around the peak hour
        for i in range(18):
            assert result[i] == pytest.approx(result[35 - i], rel=1e-9)


class TestUpsampleConstant:
    """Tests for constant upsampling (equal distribution)."""

    def test_simple_division(self):
        """Test that hourly values are divided by 4."""
        hourly = {
            0: 1000,
            1: 2000,
            2: 1500,
        }

        result = _upsample_constant(hourly)

        # Each hour divided into 4 equal parts
        assert result[0] == 250  # 1000/4
        assert result[1] == 250
        assert result[2] == 250
        assert result[3] == 250

        assert result[4] == 500  # 2000/4
        assert result[5] == 500
        assert result[6] == 500
        assert result[7] == 500

        assert result[8] == 375  # 1500/4
        assert result[9] == 375
        assert result[10] == 375
        assert result[11] == 375

    def test_energy_conservation(self):
        """Test that total energy is exactly conserved."""
        hourly = {
            0: 1234,
            1: 5678,
        }

        result = _upsample_constant(hourly)

        # Sum should equal original
        hour0_total = sum(result[i] for i in range(0, 4))
        hour1_total = sum(result[i] for i in range(4, 8))

        assert hour0_total == pytest.approx(1234, abs=0.001)
        assert hour1_total == pytest.approx(5678, abs=0.001)


class TestUpsampleForecast:
    """Tests for the main upsample_forecast function."""

    def test_linear_method(self):
        """Test that linear method is called correctly."""
        hourly = {0: 1000, 1: 2000}
        result = upsample_forecast(hourly, target_resolution=15, method='linear')

        # Should use linear interpolation
        assert len(result) == 8
        assert result[0] == pytest.approx(2000 / 9, rel=1e-9)
        assert result[0] != result[3]

    def test_constant_method(self):
        """Test that constant method is called correctly."""
        hourly = {0: 1000, 1: 2000}
        result = upsample_forecast(hourly, target_resolution=15, method='constant')

        # Should use constant distribution
        assert result[0] == 250  # 1000/4
        assert result[1] == 250
        assert result[2] == 250
        assert result[3] == 250

    def test_invalid_resolution(self):
        """Test that invalid resolution raises error."""
        hourly = {0: 1000}

        with pytest.raises(ValueError, match="Only 15-minute resolution"):
            upsample_forecast(hourly, target_resolution=30, method='linear')

    def test_invalid_method(self):
        """Test that invalid method raises error."""
        hourly = {0: 1000}

        with pytest.raises(ValueError, match="Unknown upsampling method"):
            upsample_forecast(hourly, target_resolution=15, method='invalid')

    def test_empty_input(self):
        """Test handling of empty input."""
        result = upsample_forecast({}, target_resolution=15, method='linear')
        assert result == {}


class TestDownsampleToHourly:
    """Tests for downsampling 15-min to hourly."""

    def test_simple_summing(self):
        """Test that quarters are summed correctly."""
        data_15min = {
            0: 250,  # Hour 0
            1: 300,
            2: 350,
            3: 400,
            4: 500,  # Hour 1
            5: 500,
            6: 500,
            7: 500,
        }

        result = downsample_to_hourly(data_15min)

        assert result[0] == 1300  # 250+300+350+400
        assert result[1] == 2000  # 500+500+500+500

    def test_incomplete_hour(self):
        """Test handling of incomplete hours."""
        data_15min = {
            0: 250,
            1: 250,
            2: 250,
            # Missing quarter 3
        }

        result = downsample_to_hourly(data_15min)

        assert result[0] == 750  # Only 3 quarters

    def test_energy_conservation(self):
        """Test that total energy is conserved."""
        data_15min = {i: 100 for i in range(20)}  # 5 hours of data

        result = downsample_to_hourly(data_15min)

        total_15min = sum(data_15min.values())
        total_hourly = sum(result.values())

        assert total_hourly == total_15min


class TestAverageToHourly:
    """Tests for averaging 15-min prices to hourly."""

    def test_simple_averaging(self):
        """Test that quarters are averaged correctly."""
        data_15min = {
            0: 10,  # Hour 0
            1: 12,
            2: 14,
            3: 16,
            4: 20,  # Hour 1
            5: 20,
            6: 20,
            7: 20,
        }

        result = average_to_hourly(data_15min)

        assert result[0] == pytest.approx(13, rel=0.01)  # (10+12+14+16)/4
        assert result[1] == pytest.approx(20, rel=0.01)  # (20+20+20+20)/4

    def test_incomplete_hour(self):
        """Test averaging with incomplete hours."""
        data_15min = {
            0: 10,
            1: 20,
            # Only 2 quarters
        }

        result = average_to_hourly(data_15min)

        assert result[0] == pytest.approx(15, rel=0.01)  # (10+20)/2


class TestRealWorldScenario:
    """Integration tests with realistic data."""

    def test_solar_forecast_upsampling(self):
        """Test upsampling a realistic solar forecast."""
        # Typical solar production curve
        hourly = {
            0: 0,      # Night
            1: 0,
            2: 100,    # Dawn
            3: 500,
            4: 1500,   # Morning
            5: 2500,
            6: 3000,   # Midday
            7: 2500,
            8: 1500,   # Afternoon
            9: 500,
            10: 100,   # Dusk
            11: 0,     # Night
        }

        result = upsample_forecast(hourly, target_resolution=15, method='linear')

        # Should have 12 hours * 4 quarters = 48 intervals
        assert len(result) >= 44  # At least up to hour 11

        # Check that values are reasonable (positive)
        assert all(v >= 0 for v in result.values())

        # Check peak is in the middle
        max_interval = max(result.items(), key=lambda x: x[1])
        assert 20 < max_interval[0] < 30  # Around midday (hours 5-7)

    def test_price_forecast_upsampling(self):
        """Test upsampling electricity prices."""
        # Typical price pattern
        hourly = {
            0: 0.20,  # Night (cheap)
            1: 0.22,
            2: 0.30,  # Morning peak
            3: 0.35,
            4: 0.25,  # Midday
            5: 0.28,
            6: 0.38,  # Evening peak
            7: 0.40,
            8: 0.25,  # Late evening
        }

        result = upsample_forecast(hourly, target_resolution=15, method='constant')

        # Each hour should have 4 identical quarters
        assert result[0] == result[1] == result[2] == result[3] == 0.05  # 0.20/4
        assert result[24] == result[25] == result[26] == result[27] == pytest.approx(0.095, rel=0.01)  # 0.38/4

    def test_roundtrip_conversion(self):
        """Test that downsampling after upsampling restores the hourly values."""
        original_hourly = {
            0: 1000,
            1: 1500,
            2: 2000,
            3: 1800,
        }

        # Upsample to 15-min
        upsampled = upsample_forecast(original_hourly, target_resolution=15, method='linear')

        # Downsample back to hourly
        downsampled = downsample_to_hourly(upsampled)

        # Energy is preserved per hour, so the roundtrip is exact
        assert downsampled == pytest.approx(original_hourly, rel=1e-9)


class TestUpsampleLinear30:
    """Tests for linear upsampling of 30-minute source data to 15-minute intervals."""

    def test_rising_power_ramp(self):
        """Test that power is interpolated, not duplicated, on a rising ramp."""
        buckets_30min = {
            0: 500,   # Bucket 0: 500 Wh -> avg power 1000 W
            1: 1000,  # Bucket 1: 1000 Wh -> avg power 2000 W
        }

        result = upsample_forecast(buckets_30min, target_resolution=15,
                                   method='linear', source_resolution=30)

        # Power at quarter midpoints: 1000, 1250 | 1750, 2000 W,
        # each bucket scaled to its own energy.
        assert result[0] == pytest.approx(2000 / 9, rel=1e-9)
        assert result[1] == pytest.approx(2500 / 9, rel=1e-9)
        assert result[2] == pytest.approx(1400 / 3, rel=1e-9)
        assert result[3] == pytest.approx(1600 / 3, rel=1e-9)
        assert result[0] + result[1] == pytest.approx(500, rel=1e-9)
        assert result[2] + result[3] == pytest.approx(1000, rel=1e-9)

        # The two quarters of the first bucket must NOT be identical:
        # plain halving/doubling of the 30-min value would yield 250/250.
        assert result[0] != result[1]

    def test_falling_power_ramp(self):
        """Test interpolation on a falling ramp (power decreases over the bucket)."""
        buckets_30min = {
            0: 1000,  # 2000 W
            1: 500,   # 1000 W
        }

        result = upsample_forecast(buckets_30min, target_resolution=15,
                                   method='linear', source_resolution=30)

        # Mirror image of the rising ramp
        assert result[0] == pytest.approx(1600 / 3, rel=1e-9)
        assert result[1] == pytest.approx(1400 / 3, rel=1e-9)
        assert result[2] == pytest.approx(2500 / 9, rel=1e-9)
        assert result[3] == pytest.approx(2000 / 9, rel=1e-9)
        assert result[0] != result[1]

    def test_constant_power(self):
        """Test that constant power degenerates to equal quarters."""
        buckets_30min = {
            0: 500,
            1: 500,
            2: 500,
        }

        result = upsample_forecast(buckets_30min, target_resolution=15,
                                   method='linear', source_resolution=30)

        # 1000 W constant -> 250 Wh per quarter
        for i in range(6):  # 3 buckets * 2 quarters
            assert result[i] == pytest.approx(250, rel=0.01)

    def test_zero_values_sunrise(self):
        """Test ramp starting from zero (sunrise), no negative values."""
        buckets_30min = {
            0: 0,
            1: 500,  # 1000 W
        }

        result = upsample_forecast(buckets_30min, target_resolution=15,
                                   method='linear', source_resolution=30)

        # The dark bucket stays dark; the sunrise bucket ramps up and keeps
        # its 500 Wh: power 750, 1000 W -> 500 * 3/7, 500 * 4/7
        assert result[0] == 0
        assert result[1] == 0
        assert result[2] == pytest.approx(1500 / 7, rel=1e-9)
        assert result[3] == pytest.approx(2000 / 7, rel=1e-9)
        assert all(v >= 0 for v in result.values())

    def test_last_bucket_flat_to_the_right(self):
        """The last bucket has no successor: its power stays flat to the right."""
        buckets_30min = {
            0: 800,
            1: 800,  # last bucket, same power as its predecessor
        }

        result = upsample_forecast(buckets_30min, target_resolution=15,
                                   method='linear', source_resolution=30)

        for i in range(4):
            assert result[i] == pytest.approx(400, rel=1e-9)

    def test_realistic_solar_curve(self):
        """Test upsampling a realistic 30-minute solar day curve."""
        # Night - ramp up - peak - ramp down - night (30-min buckets)
        buckets_30min = {
            0: 0,     # Night
            1: 0,
            2: 50,    # Dawn
            3: 250,
            4: 750,   # Morning
            5: 1250,
            6: 1500,  # Midday peak
            7: 1250,
            8: 750,   # Afternoon
            9: 250,
            10: 50,   # Dusk
            11: 0,    # Night
        }

        result = upsample_forecast(buckets_30min, target_resolution=15,
                                   method='linear', source_resolution=30)

        # 12 buckets * 2 quarters = 24 intervals
        assert len(result) == 24

        # All values are non-negative
        assert all(v >= 0 for v in result.values())

        # Peak is around midday (bucket 6 -> intervals 12/13)
        max_interval = max(result.items(), key=lambda x: x[1])
        assert 10 <= max_interval[0] <= 14


class TestUpsampleConstant30:
    """Tests for constant upsampling of 30-minute source data."""

    def test_simple_division(self):
        """Test that 30-minute values are divided by 2."""
        buckets_30min = {
            0: 500,
            1: 1000,
        }

        result = upsample_forecast(buckets_30min, target_resolution=15,
                                   method='constant', source_resolution=30)

        assert result[0] == 250  # 500/2
        assert result[1] == 250
        assert result[2] == 500  # 1000/2
        assert result[3] == 500

    def test_energy_conservation(self):
        """Test that total energy is exactly conserved per bucket."""
        buckets_30min = {
            0: 1234,
            1: 5678,
        }

        result = upsample_forecast(buckets_30min, target_resolution=15,
                                   method='constant', source_resolution=30)

        assert result[0] + result[1] == pytest.approx(1234, abs=0.001)
        assert result[2] + result[3] == pytest.approx(5678, abs=0.001)


class TestDownsample30:
    """Tests for downsampling 30-minute intervals to hourly."""

    def test_pair_summing(self):
        """Test that pairs of 30-minute buckets are summed per hour."""
        data_30min = {
            0: 500,  # Hour 0
            1: 700,
            2: 300,  # Hour 1
            3: 100,
        }

        result = downsample_to_hourly(data_30min, source_resolution=30)

        assert result[0] == 1200  # 500+700
        assert result[1] == 400   # 300+100

    def test_energy_conservation(self):
        """Test that total energy is exactly conserved."""
        data_30min = {i: 100 + i * 10 for i in range(10)}  # 5 hours of data

        result = downsample_to_hourly(data_30min, source_resolution=30)

        assert sum(result.values()) == pytest.approx(sum(data_30min.values()), abs=0.001)

    def test_incomplete_hour(self):
        """Test handling of an hour with only one bucket present."""
        data_30min = {
            0: 500,
            # Missing bucket 1
        }

        result = downsample_to_hourly(data_30min, source_resolution=30)

        assert result[0] == 500


class TestSourceResolutionValidation:
    """Validation and regression tests for the source_resolution parameter."""

    def test_invalid_source_resolution_upsample(self):
        """Test that invalid source resolutions raise ValueError on upsampling."""
        data = {0: 1000}

        for invalid in (20, 45):
            with pytest.raises(ValueError, match="source resolution"):
                upsample_forecast(data, target_resolution=15,
                                  method='linear', source_resolution=invalid)

    def test_invalid_source_resolution_downsample(self):
        """Test that invalid source resolutions raise ValueError on downsampling."""
        data = {0: 1000}

        for invalid in (20, 45, 60):
            with pytest.raises(ValueError, match="source resolution"):
                downsample_to_hourly(data, source_resolution=invalid)

    def test_target_resolution_30_still_invalid(self):
        """Test that 30 is only allowed as source, never as target resolution."""
        data = {0: 1000}

        with pytest.raises(ValueError, match="Only 15-minute resolution"):
            upsample_forecast(data, target_resolution=30,
                              method='linear', source_resolution=30)

    def test_empty_input_30min(self):
        """Test handling of empty input with 30-minute source resolution."""
        result = upsample_forecast({}, target_resolution=15,
                                   method='linear', source_resolution=30)
        assert result == {}

        assert downsample_to_hourly({}, source_resolution=30) == {}

    def test_roundtrip_30_to_15_to_60(self):
        """Test that 30->15->60 matches the direct 30->60 sum per hour."""
        data_30min = {
            0: 500,
            1: 700,
            2: 900,
            3: 600,
        }

        upsampled = upsample_forecast(data_30min, target_resolution=15,
                                      method='linear', source_resolution=30)
        via_15min = downsample_to_hourly(upsampled)
        direct = downsample_to_hourly(data_30min, source_resolution=30)

        assert via_15min == pytest.approx(direct, rel=1e-9)

    def test_default_source_resolution_unchanged(self):
        """Test that omitting source_resolution keeps the previous 60/15 behavior."""
        hourly = {0: 1000, 1: 2000}

        explicit = upsample_forecast(hourly, target_resolution=15,
                                     method='linear', source_resolution=60)
        implicit = upsample_forecast(hourly, target_resolution=15, method='linear')
        assert explicit == implicit
        assert implicit[0] == pytest.approx(2000 / 9, rel=1e-9)

        data_15min = {0: 250, 1: 300, 2: 350, 3: 400}
        assert downsample_to_hourly(data_15min) == \
            downsample_to_hourly(data_15min, source_resolution=15)
