""" Time grid of the evcc optimizer simulation

The request comes with slots of any positive length ``dt`` (seconds): a
partial first slot, 15-minute slots and, after evcc's coarsening, hourly or
odd bridging slots; other clients may send shorter slots. The batcontrol
logic works on 15-minute slots, so the request is mapped onto internal
slots of about 900 s:

- slot 0 and every later request slot of at least 900 s is split into
  ``n = max(1, round(dt / 900))`` equal internal slots,
- consecutive later request slots shorter than 900 s are merged first and
  their total is split the same way (twenty 5-minute slots become four
  15-minute slots).

The mapping between both grids is the time overlap of their slots:
energies are distributed and summed back proportionally to it, prices are
time-weighted, a value that belongs to the END of a request slot (SoC goal,
SoC cap) goes to the internal slot that contains that end, and the state of
charge at the end of a request slot is interpolated inside its internal
slot.

Time base: slot 0 ends at ``now + dt[0]``. evcc makes that a 15-minute
boundary; within ``SNAP_SECONDS`` of one the boundary is used, so a request
solved a moment after it was built (across a boundary) keeps its clock.
Otherwise slot 0 is taken to end ``n`` slots after the start of the
interval that contains ``now``. Every later internal slot is stamped from
the cumulative duration after slot 0, rounded to the 15-minute grid. A slot
shorter than 900 s is stamped that long before its (rounded) end, so the
logic derives the same remaining time from its timestamp as from its
length.
"""
import datetime
from dataclasses import dataclass
from typing import List, Sequence, Tuple

import numpy as np

SLOT_SECONDS = 900
_SLOT = datetime.timedelta(seconds=SLOT_SECONDS)
# slot 0 ending this close to a 15-minute boundary ends on it
SNAP_SECONDS = 60
# Upper bound of the internal grid (15.6 days of 15-minute slots): the
# rolling simulation costs O(slots^2) without max_forecast_hours.
MAX_INTERNAL_SLOTS = 1500
_TOLERANCE = 1e-6


def floor_to_slot(now: datetime.datetime) -> datetime.datetime:
    """ Start (UTC) of the 15-minute interval that contains ``now``. """
    if now.tzinfo is None:
        raise ValueError('now must be timezone aware')
    utc = now.astimezone(datetime.timezone.utc)
    return utc.replace(minute=utc.minute - utc.minute % 15,
                       second=0, microsecond=0)


def _check_dt(dt: Sequence[float]) -> np.ndarray:
    request_dt = np.asarray(dt, dtype=float)
    if request_dt.ndim != 1 or len(request_dt) == 0:
        raise ValueError('dt must be a non-empty list')
    if not np.all(np.isfinite(request_dt)) or np.any(request_dt <= 0):
        raise ValueError('dt must be positive')
    return request_dt


def _pieces(total: float) -> int:
    return max(1, int(round(total / SLOT_SECONDS)))


def _segments(request_dt: np.ndarray) -> List[Tuple[float, int]]:
    """ (duration s, internal slot count) of every segment, in order.

    A segment is slot 0, a later slot of at least 900 s, or a run of
    consecutive later slots shorter than 900 s.
    """
    segments = [(float(request_dt[0]), _pieces(request_dt[0]))]
    run = 0.0
    for value in request_dt[1:]:
        if value < SLOT_SECONDS:
            run += float(value)
            continue
        if run > 0:
            segments.append((run, _pieces(run)))
            run = 0.0
        segments.append((float(value), _pieces(value)))
    if run > 0:
        segments.append((run, _pieces(run)))
    return segments


def internal_slot_count(dt: Sequence[float]) -> int:
    """ Number of internal slots TimeGrid.build would create for dt.

    Cheap, it never builds the grid. Raises ValueError for an invalid dt.
    """
    return sum(count for _, count in _segments(_check_dt(dt)))


def _anchor(now: datetime.datetime, dt0: float,
            count0: int) -> datetime.datetime:
    """ End (UTC) of request slot 0 on the 15-minute grid. """
    end = now.astimezone(datetime.timezone.utc) + \
        datetime.timedelta(seconds=dt0)
    nearest = floor_to_slot(end + _SLOT / 2)
    if abs((end - nearest).total_seconds()) <= SNAP_SECONDS:
        return nearest
    return floor_to_slot(now) + count0 * _SLOT


def _timestamps(anchor: datetime.datetime, dt_s: np.ndarray,
                count0: int) -> List[datetime.datetime]:
    """ Start of every internal slot as the logic sees it (UTC). """
    stamps = [anchor - (count0 - j) * _SLOT for j in range(count0)]
    stamps[0] = anchor - (count0 - 1) * _SLOT - datetime.timedelta(
        seconds=min(float(dt_s[0]), float(SLOT_SECONDS)))
    offset = 0.0
    for length in dt_s[count0:]:
        length = float(length)
        if length < SLOT_SECONDS:
            end = round((offset + length) / SLOT_SECONDS) * SLOT_SECONDS
            start = max(end - length, 0.0)
        else:
            start = round(offset / SLOT_SECONDS) * SLOT_SECONDS
        stamps.append(anchor + datetime.timedelta(seconds=start))
        offset += length
    return stamps


@dataclass(frozen=True)
class TimeGrid:  # pylint: disable=too-many-instance-attributes
    """ Mapping between request slots and internal slots of about 900 s.

    request_dt: s per request slot. dt_s: s per internal slot.
    owner: request slot that contains the start of each internal slot.
    starts: internal slot that contains the start of each request slot.
    counts: internal slots that start inside each request slot (0 for a
    short slot merged into a slot that started earlier).
    timestamps: tz-aware start of every internal slot (logic time base).
    overlap: (request slot, internal slot, seconds) triples of the time
    both share; ends: internal slot that contains the end of each request
    slot; end_fraction: share of that internal slot that lies before it.
    """
    request_dt: np.ndarray
    counts: np.ndarray
    dt_s: np.ndarray
    owner: np.ndarray
    starts: np.ndarray
    timestamps: Tuple[datetime.datetime, ...]
    overlap: Tuple[np.ndarray, np.ndarray, np.ndarray]
    ends: np.ndarray
    end_fraction: np.ndarray

    @classmethod
    def build(cls, dt: Sequence[float], now: datetime.datetime,
              timezone: datetime.tzinfo) -> 'TimeGrid':
        """ Grid for the request slot lengths ``dt`` (s) starting at now.

        Raises ValueError for an invalid dt, a naive now or a grid with
        more than MAX_INTERNAL_SLOTS internal slots.
        """
        # pylint: disable=too-many-locals
        request_dt = _check_dt(dt)
        if now.tzinfo is None:
            raise ValueError('now must be timezone aware')
        segments = _segments(request_dt)
        size = sum(count for _, count in segments)
        if size > MAX_INTERNAL_SLOTS:
            raise ValueError(
                f'the request covers {size} slots of 15 minutes, at most'
                f' {MAX_INTERNAL_SLOTS} are supported')
        dt_s = np.concatenate([np.full(count, total / count)
                               for total, count in segments])

        req_edges = np.concatenate(([0.0], np.cumsum(request_dt)))
        int_edges = np.concatenate(([0.0], np.cumsum(dt_s)))
        int_edges[-1] = req_edges[-1]   # same total, no rounding drift
        owner = np.clip(np.searchsorted(req_edges, int_edges[:-1] + _TOLERANCE,
                                        side='right') - 1,
                        0, len(request_dt) - 1)
        starts = np.clip(np.searchsorted(int_edges, req_edges[:-1] + _TOLERANCE,
                                         side='right') - 1,
                         0, size - 1)
        counts = np.bincount(owner, minlength=len(request_dt))
        ends = np.clip(np.searchsorted(int_edges, req_edges[1:] - _TOLERANCE,
                                       side='left') - 1, 0, size - 1)
        end_fraction = np.clip(
            (req_edges[1:] - int_edges[ends]) / dt_s[ends], 0.0, 1.0)
        overlap = _overlap(req_edges, int_edges)

        stamps = _timestamps(_anchor(now, request_dt[0], segments[0][1]),
                             dt_s, segments[0][1])
        timestamps = tuple(t.astimezone(timezone) for t in stamps)
        return cls(request_dt, counts, dt_s, owner, starts, timestamps,
                   overlap, ends, end_fraction)

    @property
    def size(self) -> int:
        """ Number of internal slots. """
        return len(self.dt_s)

    @property
    def request_size(self) -> int:
        """ Number of request slots. """
        return len(self.request_dt)

    @property
    def dt_h(self) -> np.ndarray:
        """ Hours per internal slot. """
        return self.dt_s / 3600.0

    def split_energy(self, values: Sequence[float]) -> np.ndarray:
        """ Energy per request slot -> energy per internal slot (Wh),
        proportional to the time shared. """
        arr = self._check(values)
        req, intern, seconds = self.overlap
        out = np.zeros(self.size)
        np.add.at(out, intern, arr[req] * seconds / self.request_dt[req])
        return out

    def split_value(self, values: Sequence[float]) -> np.ndarray:
        """ Intensive value (price, power) per internal slot: the time
        weighted mean of the request slots it covers. """
        arr = self._check(values)
        req, intern, seconds = self.overlap
        out = np.zeros(self.size)
        np.add.at(out, intern, arr[req] * seconds / self.dt_s[intern])
        return out

    def split_end_value(self, values: Sequence[float],
                        strictest: str = 'max') -> np.ndarray:
        """ A value at the END of a request slot (SoC goal / cap) goes to
        the internal slot that contains that end; the other internal slots
        get 0 (= none). Two ends in one internal slot (merged short slots)
        keep the strictest value: 'max' for a goal, 'min' (of the positive
        ones) for a cap. """
        arr = self._check(values)
        out = np.zeros(self.size)
        for index, value in zip(self.ends, arr):
            if value <= 0:
                continue
            current = out[index]
            if current <= 0:
                out[index] = value
            elif strictest == 'min':
                out[index] = min(current, value)
            else:
                out[index] = max(current, value)
        return out

    def merge_energy(self, values: Sequence[float]) -> np.ndarray:
        """ Energy per internal slot -> energy per request slot, split
        proportionally to the time shared. """
        arr = np.asarray(values, dtype=float)
        if arr.shape != (self.size,):
            raise ValueError('array length does not match the internal slots')
        req, intern, seconds = self.overlap
        out = np.zeros(self.request_size)
        np.add.at(out, req, arr[intern] * seconds / self.dt_s[intern])
        return out

    def merge_state(self, values: Sequence[float]) -> np.ndarray:
        """ State at the end of each internal slot -> at the end of each
        request slot (interpolated inside the internal slot that contains
        that end; the value of that slot where both ends coincide). """
        arr = np.asarray(values, dtype=float)
        if arr.shape != (self.size,):
            raise ValueError('array length does not match the internal slots')
        before = np.where(self.ends > 0, arr[np.maximum(self.ends - 1, 0)],
                          arr[self.ends])
        return before + (arr[self.ends] - before) * self.end_fraction

    def _check(self, values: Sequence[float]) -> np.ndarray:
        arr = np.asarray(values, dtype=float)
        if arr.shape != (self.request_size,):
            raise ValueError('array length does not match the request slots')
        return arr


def _overlap(req_edges: np.ndarray, int_edges: np.ndarray
             ) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """ (request slot, internal slot, seconds) for every pair of slots that
    share time. Both edge arrays start at 0 and end at the same total. """
    reqs, ints, secs = [], [], []
    r, k = 0, 0
    n_req, n_int = len(req_edges) - 1, len(int_edges) - 1
    while r < n_req and k < n_int:
        shared = min(req_edges[r + 1], int_edges[k + 1]) - \
            max(req_edges[r], int_edges[k])
        if shared > _TOLERANCE:
            reqs.append(r)
            ints.append(k)
            secs.append(shared)
        if req_edges[r + 1] <= int_edges[k + 1] + _TOLERANCE:
            r += 1
        else:
            k += 1
    return (np.asarray(reqs, dtype=int), np.asarray(ints, dtype=int),
            np.asarray(secs, dtype=float))
