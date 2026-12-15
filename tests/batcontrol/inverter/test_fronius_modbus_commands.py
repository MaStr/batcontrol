import pytest

from batcontrol.inverter.fronius_modbus.commands import (
    FULL_RATE_PERCENT,
    STORCTL_CHARGE_LIMIT,
    STORCTL_DISCHARGE_LIMIT,
    build_allow_discharge_register_writes,
    build_avoid_discharge_register_writes,
    build_force_charge_register_writes,
    build_limit_battery_charge_register_writes,
    full_rate_register_value,
    signed_to_unsigned_16,
    watts_to_pct_register_value,
)

STORAGE_START = 40345
REG_STORCTL_MOD = 40348
REG_OUTWRTE = 40355
REG_INWRTE = 40356
REG_RVRT_TMS = 40358
REG_CHAGRISET = 40360


def as_write_map(writes):
    write_map = {write.register: write.value for write in writes}

    assert len(write_map) == len(writes)

    return write_map


def test_watts_to_pct_register_value_scales_partial_rate():
    assert watts_to_pct_register_value(1250, 5000) == 2500


def test_watts_to_pct_register_value_supports_custom_scale_factor():
    assert watts_to_pct_register_value(1250, 5000, scale_factor=-1) == 250


def test_watts_to_pct_register_value_rejects_non_positive_max_charge_rate():
    try:
        watts_to_pct_register_value(1250, 0)
    except ValueError as exc:
        assert str(exc) == "max_charge_rate must be greater than 0, got 0"
    else:
        raise AssertionError("Expected watts_to_pct_register_value to reject max_charge_rate <= 0")


def test_signed_to_unsigned_16_masks_large_negative_values():
    assert signed_to_unsigned_16(-70000) == (-70000 & 0xFFFF)


def test_force_charge_uses_negative_outwrte_value():
    write_map = as_write_map(
        build_force_charge_register_writes(STORAGE_START, 3000, 5000, revert_seconds=900)
    )

    assert list(write_map.keys()) == [
        REG_CHAGRISET,
        REG_RVRT_TMS,
        REG_OUTWRTE,
        REG_INWRTE,
        REG_STORCTL_MOD,
    ]
    assert write_map[REG_CHAGRISET] == 1
    assert write_map[REG_RVRT_TMS] == 900
    assert write_map[REG_OUTWRTE] == signed_to_unsigned_16(-6000)
    assert write_map[REG_INWRTE] == FULL_RATE_PERCENT
    assert write_map[REG_STORCTL_MOD] == STORCTL_DISCHARGE_LIMIT


def test_avoid_discharge_sets_zero_outwrte_and_preserves_revert_timer():
    write_map = as_write_map(
        build_avoid_discharge_register_writes(STORAGE_START, revert_seconds=900)
    )

    assert list(write_map.keys()) == [
        REG_RVRT_TMS,
        REG_OUTWRTE,
        REG_INWRTE,
        REG_STORCTL_MOD,
    ]
    assert write_map[REG_RVRT_TMS] == 900
    assert write_map[REG_OUTWRTE] == 0
    assert write_map[REG_INWRTE] == FULL_RATE_PERCENT
    assert write_map[REG_STORCTL_MOD] == STORCTL_DISCHARGE_LIMIT


def test_allow_discharge_restores_auto_defaults_and_clears_revert_timer():
    write_map = as_write_map(build_allow_discharge_register_writes(STORAGE_START))

    assert list(write_map.keys()) == [
        REG_STORCTL_MOD,
        REG_OUTWRTE,
        REG_INWRTE,
        REG_RVRT_TMS,
    ]
    assert write_map[REG_STORCTL_MOD] == 0
    assert write_map[REG_OUTWRTE] == FULL_RATE_PERCENT
    assert write_map[REG_INWRTE] == FULL_RATE_PERCENT
    assert write_map[REG_RVRT_TMS] == 0


def test_limit_battery_charge_uses_positive_inwrte_and_preserves_discharge():
    write_map = as_write_map(
        build_limit_battery_charge_register_writes(
            STORAGE_START,
            2000,
            5000,
            revert_seconds=900,
        )
    )

    assert list(write_map.keys()) == [
        REG_RVRT_TMS,
        REG_OUTWRTE,
        REG_INWRTE,
        REG_STORCTL_MOD,
    ]
    assert write_map[REG_RVRT_TMS] == 900
    assert write_map[REG_OUTWRTE] == FULL_RATE_PERCENT
    assert write_map[REG_INWRTE] == 4000
    assert write_map[REG_STORCTL_MOD] == STORCTL_CHARGE_LIMIT


def test_force_charge_clamps_above_max_charge_rate():
    write_map = as_write_map(
        build_force_charge_register_writes(STORAGE_START, 6000, 5000)
    )

    assert write_map[REG_OUTWRTE] == signed_to_unsigned_16(-10000)


def test_limit_battery_charge_clamps_above_max_charge_rate():
    write_map = as_write_map(
        build_limit_battery_charge_register_writes(STORAGE_START, 6000, 5000)
    )

    assert write_map[REG_INWRTE] == FULL_RATE_PERCENT


def test_limit_battery_charge_handles_zero_rate():
    write_map = as_write_map(
        build_limit_battery_charge_register_writes(STORAGE_START, 0, 5000)
    )

    assert write_map[REG_INWRTE] == 0


def test_force_charge_allows_zero_revert_timer_when_requested():
    write_map = as_write_map(
        build_force_charge_register_writes(STORAGE_START, 3000, 5000, revert_seconds=0)
    )

    assert write_map[REG_RVRT_TMS] == 0


def test_limit_battery_charge_allows_zero_revert_timer_when_requested():
    write_map = as_write_map(
        build_limit_battery_charge_register_writes(STORAGE_START, 2000, 5000, revert_seconds=0)
    )

    assert write_map[REG_RVRT_TMS] == 0


@pytest.mark.parametrize(
    "builder,args",
    [
        (build_force_charge_register_writes, (3000, 5000)),
        (build_avoid_discharge_register_writes, ()),
        (build_limit_battery_charge_register_writes, (2000, 5000)),
    ],
)
def test_builders_reject_negative_revert_seconds(builder, args):
    with pytest.raises(
            ValueError,
            match="revert_seconds must be a whole number between 0 and 28800"):
        builder(STORAGE_START, *args, revert_seconds=-1)


@pytest.mark.parametrize(
    "builder,args",
    [
        (build_force_charge_register_writes, (3000, 5000)),
        (build_avoid_discharge_register_writes, ()),
        (build_limit_battery_charge_register_writes, (2000, 5000)),
    ],
)
def test_builders_reject_too_large_revert_seconds(builder, args):
    with pytest.raises(
            ValueError,
            match="revert_seconds must be a whole number between 0 and 28800"):
        builder(STORAGE_START, *args, revert_seconds=28801)


def test_max_revert_seconds_is_accepted():
    write_map = as_write_map(
        build_avoid_discharge_register_writes(STORAGE_START, revert_seconds=28800))
    assert write_map[REG_RVRT_TMS] == 28800


# Issue #546: the writes use InOutWRte_SF as read from the inverter
@pytest.mark.parametrize("scale_factor, expected", [
    (-2, 10000), (-1, 1000), (0, 100), (1, 10), (2, 1)])
def test_full_rate_register_value_follows_scale_factor(scale_factor, expected):
    assert full_rate_register_value(scale_factor) == expected


@pytest.mark.parametrize("scale_factor", [-3, 3])
def test_full_rate_register_value_rejects_unusable_scale_factor(scale_factor):
    with pytest.raises(ValueError, match="InOutWRte_SF"):
        full_rate_register_value(scale_factor)


def test_full_rate_default_matches_constant():
    assert full_rate_register_value() == FULL_RATE_PERCENT


def test_force_charge_uses_given_scale_factor():
    write_map = as_write_map(build_force_charge_register_writes(
        STORAGE_START, 2500, 5000, scale_factor=-1))

    assert write_map[REG_OUTWRTE] == signed_to_unsigned_16(-500)
    assert write_map[REG_INWRTE] == 1000


def test_limit_battery_charge_uses_given_scale_factor():
    write_map = as_write_map(build_limit_battery_charge_register_writes(
        STORAGE_START, 2500, 5000, scale_factor=-1))

    assert write_map[REG_OUTWRTE] == 1000
    assert write_map[REG_INWRTE] == 500


def test_avoid_and_allow_discharge_use_given_scale_factor():
    avoid = as_write_map(build_avoid_discharge_register_writes(
        STORAGE_START, scale_factor=-1))
    allow = as_write_map(build_allow_discharge_register_writes(
        STORAGE_START, scale_factor=-1))

    assert avoid[REG_INWRTE] == 1000
    assert allow[REG_OUTWRTE] == 1000
    assert allow[REG_INWRTE] == 1000


def test_watts_to_pct_register_value_never_exceeds_full_rate():
    assert watts_to_pct_register_value(9000, 5000, scale_factor=1) == 10
