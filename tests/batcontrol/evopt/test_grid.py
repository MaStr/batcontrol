""" Tests for evopt/grid.py - request slots <-> internal 900 s slots """
# pylint: disable=missing-function-docstring,too-few-public-methods
import datetime

import numpy as np
import pytest
import pytz

from batcontrol.evopt.grid import (
    MAX_INTERNAL_SLOTS, SLOT_SECONDS, TimeGrid, floor_to_slot,
    internal_slot_count)
from batcontrol.logic.default import DefaultLogic

BERLIN = pytz.timezone('Europe/Berlin')
NOW = BERLIN.localize(datetime.datetime(2026, 12, 14, 16, 52, 43))


def _local(grid, k):
    return grid.timestamps[k].strftime('%H:%M:%S')


class TestSplit:
    """ Slot counts and lengths """

    def test_counts_and_lengths(self):
        grid = TimeGrid.build([437, 900, 3600, 1944, 300, 2700], NOW, BERLIN)
        assert grid.counts.tolist() == [1, 1, 4, 2, 1, 3]
        assert grid.size == 12
        assert grid.request_size == 6
        assert grid.dt_s.tolist() == [437, 900, 900, 900, 900, 900,
                                      972, 972, 300, 900, 900, 900]
        assert grid.owner.tolist() == [0, 1, 2, 2, 2, 2, 3, 3, 4, 5, 5, 5]
        assert grid.starts.tolist() == [0, 1, 2, 6, 8, 9]
        assert np.allclose(grid.dt_h, grid.dt_s / 3600)

    @pytest.mark.parametrize('dt0, count', [
        (1, 1), (449, 1), (450, 1), (899, 1), (900, 1), (1349, 1),
        (1350, 2), (3600, 4), (900.5, 1)])
    def test_first_slot(self, dt0, count):
        grid = TimeGrid.build([dt0, 900], NOW, BERLIN)
        assert grid.counts[0] == count
        assert grid.dt_s[0] == pytest.approx(dt0 / count)

    def test_energy_split_and_merge_roundtrip(self):
        grid = TimeGrid.build([437, 3600, 1800], NOW, BERLIN)
        values = [43.7, 400.0, 180.0]
        split = grid.split_energy(values)
        assert split.tolist() == pytest.approx(
            [43.7, 100, 100, 100, 100, 90, 90])
        assert grid.merge_energy(split).tolist() == pytest.approx(values)

    def test_value_is_copied(self):
        grid = TimeGrid.build([437, 3600], NOW, BERLIN)
        assert grid.split_value([0.3, 0.4]).tolist() == [0.3] + [0.4] * 4

    def test_end_value_goes_to_the_last_internal_slot(self):
        grid = TimeGrid.build([437, 3600, 900], NOW, BERLIN)
        assert grid.split_end_value([1, 2, 3]).tolist() == \
            [1, 0, 0, 0, 2, 3]

    def test_merge_state_takes_the_last_value(self):
        grid = TimeGrid.build([437, 3600, 900], NOW, BERLIN)
        assert grid.merge_state([1, 2, 3, 4, 5, 6]).tolist() == [1, 5, 6]

    def test_length_mismatch(self):
        grid = TimeGrid.build([437, 3600], NOW, BERLIN)
        with pytest.raises(ValueError):
            grid.split_energy([1, 2, 3])
        with pytest.raises(ValueError):
            grid.merge_energy([1, 2])
        with pytest.raises(ValueError):
            grid.merge_state([1, 2])

    @pytest.mark.parametrize('dt', [[], [0, 900], [-5], [float('nan')]])
    def test_invalid_dt(self, dt):
        with pytest.raises(ValueError):
            TimeGrid.build(dt, NOW, BERLIN)

    def test_naive_now(self):
        with pytest.raises(ValueError):
            TimeGrid.build([900], datetime.datetime(2026, 12, 14), BERLIN)


class TestTimeBase:
    """ Timestamps the logic sees """

    def test_partial_first_slot_ends_on_the_boundary(self):
        grid = TimeGrid.build([437, 900, 900], NOW, BERLIN)
        assert _local(grid, 0) == '16:52:43'
        assert _local(grid, 1) == '17:00:00'
        assert _local(grid, 2) == '17:15:00'
        assert grid.timestamps[0].tzinfo.zone == 'Europe/Berlin'

    def test_partial_first_slot_shorter_than_elapsed_time(self):
        # evcc computed dt[0] a little earlier than now: slot 0 still ends
        # on the next boundary
        grid = TimeGrid.build([500, 900], NOW, BERLIN)
        assert _local(grid, 0) == '16:51:40'
        assert _local(grid, 1) == '17:00:00'

    def test_full_first_slot_starts_at_the_interval_start(self):
        grid = TimeGrid.build([900, 900], NOW, BERLIN)
        assert _local(grid, 0) == '16:45:00'
        assert _local(grid, 1) == '17:00:00'

    def test_hourly_first_slot(self):
        grid = TimeGrid.build([3600, 900], NOW, BERLIN)
        assert [_local(grid, k) for k in range(5)] == [
            '16:45:00', '17:00:00', '17:15:00', '17:30:00', '17:45:00']

    @pytest.mark.parametrize('dt0', [60, 437, 899])
    def test_logic_derives_dt0_from_the_timestamp(self, dt0):
        """ The logic computes the remaining time of slot 0 from the
        timestamp; it must equal dt[0]. """
        grid = TimeGrid.build([dt0, 900], NOW, BERLIN)
        logic = DefaultLogic(BERLIN, interval_minutes=15)
        # pylint: disable=protected-access
        remaining = logic._remaining_interval_hours(grid.timestamps[0])
        assert remaining * 3600 == pytest.approx(dt0)
        assert logic._remaining_interval_hours(grid.timestamps[1]) == \
            pytest.approx(0.25)

    def test_dst_change(self):
        """ 2026-10-25 03:00 CEST -> 02:00 CET: 15 minutes apart in UTC and
        the local hour repeats. """
        now = BERLIN.localize(datetime.datetime(2026, 10, 25, 1, 50))
        grid = TimeGrid.build([600] + [900] * 12, now, BERLIN)
        stamps = grid.timestamps
        for first, second in zip(stamps[1:], stamps[2:]):
            assert (second - first).total_seconds() == SLOT_SECONDS
        hours = [t.strftime('%H:%M %Z') for t in stamps[1:10]]
        assert hours[0] == '02:00 CEST'
        assert '02:00 CET' in hours

    def test_floor_to_slot(self):
        floor = floor_to_slot(NOW)
        assert floor == BERLIN.localize(datetime.datetime(2026, 12, 14, 16, 45))
        assert floor.tzinfo == datetime.timezone.utc


class TestReviewRegressions:
    """ Slot mapping and the limit on internal slots """

    def test_boundary_race_keeps_the_clock(self):
        """ evcc built the request at 16:14:58 (dt[0] = 2 s), the
        server solves it just after 16:15. """
        now = BERLIN.localize(
            datetime.datetime(2026, 12, 14, 16, 15, 0, 200000))
        grid = TimeGrid.build([2, 900, 900], now, BERLIN)
        assert [_local(grid, k) for k in range(3)] == [
            '16:14:58', '16:15:00', '16:30:00']

    def test_long_odd_first_slot(self):
        """ dt[0] = 1944 s from 16:27:36 ends at 17:00. """
        now = BERLIN.localize(datetime.datetime(2026, 12, 14, 16, 27, 36))
        grid = TimeGrid.build([1944, 3600, 3600], now, BERLIN)
        assert grid.counts.tolist() == [2, 4, 4]
        assert [_local(grid, k) for k in range(4)] == [
            '16:30:00', '16:45:00', '17:00:00', '17:15:00']
        assert _local(grid, 6) == '18:00:00'

    def test_timestamps_follow_the_cumulative_duration(self):
        grid = TimeGrid.build([437, 900, 1800, 2700, 900], NOW, BERLIN)
        assert [_local(grid, k) for k in range(grid.size)] == [
            '16:52:43', '17:00:00', '17:15:00', '17:30:00', '17:45:00',
            '18:00:00', '18:15:00', '18:30:00']

    def test_short_slots_are_merged(self):
        """ 5-minute slots become 15-minute internal slots. """
        grid = TimeGrid.build([437] + [300] * 6, NOW, BERLIN)
        assert grid.size == 3
        assert grid.dt_s.tolist() == [437, 900, 900]
        assert [_local(grid, k) for k in range(3)] == [
            '16:52:43', '17:00:00', '17:15:00']
        energy = [43.7] + [10.0, 20.0, 30.0, 40.0, 50.0, 60.0]
        split = grid.split_energy(energy)
        assert split.tolist() == pytest.approx([43.7, 60, 150])
        merged = grid.merge_energy(split)
        assert merged.sum() == pytest.approx(sum(energy))
        assert merged.tolist() == pytest.approx(
            [43.7, 20, 20, 20, 50, 50, 50])
        prices = [0.1, 0.1, 0.2, 0.3, 0.4, 0.4, 0.4]
        assert grid.split_value(prices).tolist() == pytest.approx(
            [0.1, 0.2, 0.4])

    def test_merged_end_values_and_states(self):
        grid = TimeGrid.build([437] + [300] * 6, NOW, BERLIN)
        assert grid.split_end_value([0, 0, 5, 7, 0, 9, 0]).tolist() == \
            [0, 7, 9]
        assert grid.split_end_value([0, 0, 5, 7, 0, 9, 0],
                                    strictest='min').tolist() == [0, 5, 9]
        states = grid.merge_state([100, 400, 700])
        assert states.tolist() == pytest.approx(
            [100, 200, 300, 400, 500, 600, 700])

    def test_short_slot_between_long_ones(self):
        """ A single short slot stays one slot that the logic sees with its
        real remaining time. """
        grid = TimeGrid.build([437, 900, 300, 900], NOW, BERLIN)
        assert grid.dt_s.tolist() == [437, 900, 300, 900]
        logic = DefaultLogic(BERLIN, interval_minutes=15)
        # pylint: disable=protected-access
        assert logic._remaining_interval_hours(grid.timestamps[2]) * 3600 == \
            pytest.approx(300)
        stamps = grid.timestamps
        assert all(a <= b for a, b in zip(stamps, stamps[1:]))

    def test_internal_slot_count(self):
        for dt in ([437, 900, 3600, 1944, 300, 2700], [300] * 48,
                   [437] + [300] * 6 + [3600]):
            assert internal_slot_count(dt) == TimeGrid.build(
                dt, NOW, BERLIN).size
        assert internal_slot_count([1e9]) > MAX_INTERNAL_SLOTS

    def test_huge_grid_is_refused_without_building_it(self):
        """ The number of internal slots is limited """
        with pytest.raises(ValueError):
            TimeGrid.build([1e9], NOW, BERLIN)
        with pytest.raises(ValueError):
            TimeGrid.build([900] * (MAX_INTERNAL_SLOTS + 1), NOW, BERLIN)
