""" Tests for the request and response models """
import json

import pytest
from pydantic import ValidationError

from batcontrol.evopt.app import validation_details
from batcontrol.evopt.models import OptimizationInput, OptimizationResult

from .helpers import case_files, minimal

CASES = case_files()


def details(body):
    with pytest.raises(ValidationError) as exc:
        OptimizationInput.model_validate(body)
    return validation_details(exc.value)


@pytest.mark.parametrize('path', CASES, ids=lambda p: p.stem)
def test_upstream_cases_validate(path):
    case = json.loads(path.read_text(encoding='utf-8'))
    req = OptimizationInput.model_validate(case['request'])
    assert len(req.time_series.dt) > 0
    res = OptimizationResult.model_validate(case['expected_response'])
    dumped = res.model_dump()
    assert set(dumped) == {
        'status', 'objective_value', 'limit_violations', 'batteries',
        'grid_import', 'grid_export', 'flow_direction',
        'grid_import_overshoot', 'grid_export_overshoot'}


def test_cases_were_found_somewhere():
    # an empty fixture directory must fail, not skip the fidelity tests
    assert len(CASES) >= 20


def test_defaults_match_upstream():
    req = OptimizationInput.model_validate(minimal())
    assert req.eta_c == 0.95 and req.eta_d == 0.95
    assert req.strategy.charging_strategy == 'none'
    assert req.strategy.discharging_strategy == 'none'
    assert req.grid.p_max_imp is None
    assert req.circuits == []
    bat = req.batteries[0]
    assert bat.charge_from_grid is False and bat.c_priority == 0
    assert bat.p_demand is None and bat.s_goal is None


def test_s_capacity_defaults_to_s_max():
    body = minimal()
    del body['batteries'][0]['s_capacity']
    assert OptimizationInput.model_validate(body).batteries[0].s_capacity \
        == 5000


def test_unknown_fields_are_ignored():
    body = minimal(M=1e6, whatever={'a': 1})
    body['batteries'][0]['extra'] = 3
    OptimizationInput.model_validate(body)


def test_lenient_values_upstream_accepts():
    body = minimal(eta_c=1.5, batteries=[])
    body['time_series']['dt'] = [900.5, 1]
    req = OptimizationInput.model_validate(body)
    assert req.batteries == []
    bat = minimal()['batteries'][0]
    bat.update(s_initial=9000, s_min=6000)
    OptimizationInput.model_validate(minimal(batteries=[bat]))


def test_ints_become_floats():
    req = OptimizationInput.model_validate(minimal())
    assert isinstance(req.batteries[0].s_min, float)
    assert isinstance(req.time_series.dt[0], float)


def test_required_properties():
    assert details({}) == {
        'batteries': "'batteries' is a required property",
        'time_series': "'time_series' is a required property"}


def test_non_object_root():
    assert details([]) == {'': "[] is not of type 'object'"}
    assert details(None) == {'': "None is not of type 'object'"}


def test_nested_error_paths_and_messages():
    body = minimal(eta_c='x', circuits=[{'p_max': 0, 'batteries': []}])
    body['batteries'][0].update(s_min='a', s_initial=-1)
    del body['batteries'][0]['p_a']
    body['batteries'].append(True)
    body['time_series'].update(dt=[1, 0], p_E='x')
    assert details(body) == {
        'batteries.0.s_min': "'a' is not of type 'number'",
        'batteries.0.s_initial': '-1 is less than the minimum of 0',
        'batteries.0.p_a': "'p_a' is a required property",
        'batteries.1': "True is not of type 'object'",
        'time_series.dt.1':
            '0 is less than or equal to the minimum of 0',
        'time_series.p_E': "'x' is not of type 'array'",
        'circuits.0.p_max': '0 is less than or equal to the minimum of 0',
        'circuits.0.batteries': '[] should be non-empty',
        'eta_c': "'x' is not of type 'number'",
    }


def test_enum_message():
    got = details(minimal(strategy={'charging_strategy': 'bogus'}))
    assert got == {'strategy.charging_strategy':
                   "'bogus' is not one of ['none', 'charge_before_export',"
                   " 'attenuate_demand_peaks', 'attenuate_feedin_peaks',"
                   " 'attenuate_grid_peaks']"}


def test_null_sections_are_rejected_like_upstream():
    got = details(minimal(grid=None, strategy={'charging_strategy': None}))
    assert got['grid'] == "None is not of type 'object'"
    assert got['strategy.charging_strategy'].startswith('None is not one of')


@pytest.mark.parametrize('key', ['p_max_imp', 'p_max_exp', 'prc_p_exc_imp'])
def test_null_grid_limit_is_rejected_like_upstream(key):
    # unlimited is spelled by leaving the key out, never by null
    assert details(minimal(grid={key: None})) == {
        f'grid.{key}': "None is not of type 'number'"}


def test_step_energy_maximum():
    body = minimal()
    body['time_series']['gt'] = [1e15, 0]
    assert details(body) == {
        'time_series.gt.0':
            '1000000000000000.0 is greater than the maximum of 100000000.0'}


def test_uncertainty_range():
    assert details(minimal(uncertainty={'ft_dev': 2})) == {
        'uncertainty.ft_dev': '2 is greater than the maximum of 1'}


def test_bool_is_not_a_number():
    body = minimal()
    body['time_series']['ft'] = [True, 0]
    assert details(body) == {
        'time_series.ft.0': "True is not of type 'number'"}


def test_circuit_unique():
    got = details(minimal(circuits=[{'p_max': 100, 'batteries': [0, 0]}]))
    assert got == {'circuits.0.batteries': '[0, 0] has non-unique elements'}


def test_result_defaults_have_all_keys():
    dumped = OptimizationResult().model_dump()
    assert dumped['limit_violations'] == {
        'grid_import_limit_exceeded': False, 'grid_export_limit_hit': False}
    assert dumped['grid_import_overshoot'] == []
    assert dumped['objective_value'] is None


def test_flow_direction_is_integer():
    res = OptimizationResult(flow_direction=[1, 0])
    assert res.model_dump()['flow_direction'] == [1, 0]
    assert all(type(v) is int for v in res.model_dump()['flow_direction'])


def test_numeric_fields_carry_units():
    for model in (OptimizationInput, OptimizationResult):
        stack = [model]
        seen = set()
        while stack:
            cls = stack.pop()
            if cls in seen:
                continue
            seen.add(cls)
            for name, field in cls.model_fields.items():
                ann = field.annotation
                args = getattr(ann, '__args__', ())
                if hasattr(ann, 'model_fields'):
                    stack.append(ann)
                for arg in args:
                    if hasattr(arg, 'model_fields'):
                        stack.append(arg)
                numeric = ann in (float,) or any(
                    a in (float,) for a in args)
                if numeric or (args and getattr(args[0], '__args__', None)):
                    assert 'unit' in (field.description or ''), \
                        f'{cls.__name__}.{name}'
