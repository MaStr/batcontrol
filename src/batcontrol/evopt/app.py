""" HTTP application of the evcc optimizer API

Wire compatible with evcc-io/optimizer: same routes, status codes and JSON
bodies, including the error formats. FastAPI's own 422 envelope is never
used, the request body is read and validated by hand for that reason.

The solver is injected: ``solver(request: OptimizationInput) ->
OptimizationResult``. It runs in the threadpool, never on the event loop.

The port has no authentication (evcc sends none), so the application
bounds what one request may cost: the body size, the number of slots,
batteries and circuits, and one solve at a time.
"""
import json
from http import HTTPStatus
import logging
import threading
from typing import Callable, Optional

from fastapi import FastAPI, Request, Response
from fastapi.concurrency import run_in_threadpool
from pydantic import ValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException

from .grid import MAX_INTERNAL_SLOTS, internal_slot_count
from .models import (
    CHARGING_STRATEGIES, DISCHARGING_STRATEGIES, ExplainFeedbackInput,
    ExplainInput, OptimizationInput, OptimizationResult)

logger = logging.getLogger(__name__)

SolverFn = Callable[[OptimizationInput], OptimizationResult]

VALIDATION_FAILED = 'Input payload validation failed'
MALFORMED_JSON = ('The browser (or proxy) sent a request that this server'
                  ' could not understand.')
WRONG_CONTENT_TYPE = ("Did not attempt to load JSON data because the request"
                      " Content-Type was not 'application/json'.")
NOT_ALLOWED = 'The method is not allowed for the requested URL.'
NOT_FOUND = ('The requested URL was not found on the server. If you entered'
             ' the URL manually please check your spelling and try again.')
INTERNAL_ERROR = 'Internal server error'
OPTIMIZATION_FAILED = 'Optimization failed, see the optimizer log'
BUSY = 'Optimizer busy, try again later'

# Hard limits against requests that would pin a CPU core (the port has no
# authentication). A request from evcc is about 15 kB with up to ~500
# slots and a handful of batteries, far below every limit.
MAX_BODY_BYTES = 2 * 1024 * 1024    # 413 above
MAX_SLOTS = 1500                    # request slots (len(dt)), 400 above
MAX_BATTERIES = 32                  # 400 above
MAX_CIRCUITS = 32                   # 400 above
MAX_DETAILS = 20                    # validation details per 400 answer
MAX_VALUE_CHARS = 100               # echoed input value in a message
MAX_JSON_DEPTH = 32                 # nested arrays/objects, 400 above
BUSY_WAIT_SECONDS = 5.0             # wait for a running solve, then 503

_TYPE_NAMES = {
    'model_type': 'object', 'dict_type': 'object',
    'list_type': 'array', 'tuple_type': 'array',
    'float_type': 'number', 'finite_number': 'number',
    'float_parsing': 'number', 'int_type': 'integer',
    'int_parsing': 'integer', 'int_from_float': 'integer',
    'bool_type': 'boolean', 'bool_parsing': 'boolean',
    'string_type': 'string',
}


def _dump(status: int, body: dict) -> Response:
    """ JSON the way flask_restx writes it: default separators, newline. """
    return Response(
        content=json.dumps(body) + '\n', status_code=status,
        media_type='application/json')


_CHOICES = {
    'charging_strategy': CHARGING_STRATEGIES,
    'discharging_strategy': DISCHARGING_STRATEGIES,
    'vote': ('up', 'down'),
}


def _limit(value) -> str:
    """ Schema limits 0 and 1 are integers upstream, the rest floats. """
    return repr(int(value)) if value in (0, 1) else repr(float(value))


def _num(value: float) -> str:
    """ Integral values without '.0': JSON ints stay ints upstream. """
    return str(int(value)) if float(value).is_integer() else str(value)


class _Short:  # pylint: disable=too-few-public-methods
    """ repr() of an echoed input value, cut to MAX_VALUE_CHARS. """

    def __init__(self, value):
        self.value = value

    def __repr__(self) -> str:
        text = repr(self.value)
        if len(text) > MAX_VALUE_CHARS:
            text = text[:MAX_VALUE_CHARS] + '...'
        return text


def _message(err: dict) -> str:  # pylint: disable=too-many-return-statements
    """ Phrase a pydantic error like the jsonschema message upstream sends. """
    kind = err['type']
    value = _Short(err.get('input'))
    ctx = err.get('ctx') or {}
    if kind == 'missing':
        return f"'{err['loc'][-1]}' is a required property"
    if kind in _TYPE_NAMES:
        return f"{value!r} is not of type '{_TYPE_NAMES[kind]}'"
    if kind == 'greater_than_equal':
        return f"{value!r} is less than the minimum of {_limit(ctx['ge'])}"
    if kind == 'greater_than':
        return (f"{value!r} is less than or equal to the minimum of"
                f" {_limit(ctx['gt'])}")
    if kind == 'less_than_equal':
        return f"{value!r} is greater than the maximum of {_limit(ctx['le'])}"
    if kind == 'literal_error':
        choices = list(_CHOICES.get(err['loc'][-1], ()))
        return f'{value!r} is not one of {choices}'
    if kind == 'too_short':
        return f'{value!r} should be non-empty'
    if kind == 'value_error':
        text = str(ctx.get('error', err['msg']))
        return f'{value!r} {text}'
    return err['msg']


def validation_details(exc: ValidationError) -> dict:
    """ Map pydantic errors to upstream's {dotted.path: message} details.

    At most MAX_DETAILS entries; a last entry '...' counts the rest, so a
    huge invalid array cannot produce a huge answer.
    """
    details = {}
    errors = exc.errors(include_url=False, include_context=True)
    for err in errors:
        path = '.'.join(str(part) for part in err['loc'])
        if path in details:
            continue
        if len(details) >= MAX_DETAILS:
            details['...'] = f'{len(errors) - MAX_DETAILS} more errors'
            break
        details[path] = _message(err)
    return details


class RequestRejected(Exception):
    """ A request upstream answers with 400 and a message. """

    def __init__(self, message: str, **extra):
        super().__init__(message)
        # flask_restx abort(): the keyword fields first, message last
        self.body = {**extra, 'message': message}


def check_request(req: OptimizationInput) -> None:
    """ The checks upstream runs after schema validation, in its order.

    Raises RequestRejected.
    """
    batteries = req.batteries
    if any(i >= len(batteries) for c in req.circuits for i in c.batteries):
        raise RequestRejected('Circuit battery index out of range')

    series = req.time_series
    lengths = {
        'dt': len(series.dt), 'gt': len(series.gt), 'ft': len(series.ft),
        'p_N': len(series.p_N), 'p_E': len(series.p_E),
        'p_demand': [len(b.p_demand) for b in batteries
                     if b.p_demand is not None],
        's_goal': [len(b.s_goal) for b in batteries
                   if b.s_goal is not None],
        's_cap': [len(b.s_cap) for b in batteries if b.s_cap is not None],
    }
    distinct = {lengths[k] for k in ('dt', 'gt', 'ft', 'p_N', 'p_E')}
    for key in ('p_demand', 's_goal', 's_cap'):
        distinct.update(lengths[key])
    if len(distinct) > 1:
        raise RequestRejected(
            'All time series must have the same length', lengths=lengths)
    if lengths['dt'] == 0:
        raise RequestRejected('Time series must not be empty')
    _check_size(req)

    for i, bat in enumerate(batteries):
        if bat.c_min > bat.c_max:
            raise RequestRejected(
                'Minimum charge power must not exceed maximum charge power',
                details={f'batteries.{i}.c_min':
                         f'{_num(bat.c_min)} exceeds c_max {_num(bat.c_max)}'})
        if bat.s_initial > bat.s_capacity:
            raise RequestRejected(
                'Initial state of charge must not exceed capacity',
                details={f'batteries.{i}.s_initial':
                         f'{_num(bat.s_initial)} exceeds s_capacity'
                         f' {_num(bat.s_capacity)}'})


def _check_size(req: OptimizationInput) -> None:
    """ The hard limits of this server (upstream has none). """
    if len(req.time_series.dt) > MAX_SLOTS:
        raise RequestRejected(
            f'Time series must not have more than {MAX_SLOTS} slots')
    internal = internal_slot_count(req.time_series.dt)
    if internal > MAX_INTERNAL_SLOTS:
        raise RequestRejected(
            'Time series must not cover more than'
            f' {MAX_INTERNAL_SLOTS} slots of 15 minutes, got {internal}')
    if len(req.batteries) > MAX_BATTERIES:
        raise RequestRejected(
            f'Request must not have more than {MAX_BATTERIES} batteries')
    if len(req.circuits) > MAX_CIRCUITS:
        raise RequestRejected(
            f'Request must not have more than {MAX_CIRCUITS} circuits')


def _is_json_type(content_type: str) -> bool:
    """ Flask's is_json: application/json or application/*+json. """
    mime = content_type.split(';', 1)[0].strip().lower()
    return mime == 'application/json' or (
        mime.startswith('application/') and mime.endswith('+json'))


def _parse_json(content_type: str, body: bytes):
    """ Returns (payload, None) or (None, error response). """
    if not _is_json_type(content_type):
        return None, _dump(415, {'message': WRONG_CONTENT_TYPE})
    try:
        payload = json.loads(body.decode('utf-8'))
    except (ValueError, RecursionError):
        # RecursionError: deeply nested arrays/objects
        return None, _dump(400, {'message': MALFORMED_JSON})
    if _too_deep(payload):
        return None, _dump(400, {'message': MALFORMED_JSON})
    return payload, None


def _too_deep(payload) -> bool:
    """ True if arrays/objects are nested deeper than MAX_JSON_DEPTH.

    With a large thread stack the parser accepts any depth; whatever walks
    the result recursively afterwards (validation, the error answer) would
    then fail. Iterative on purpose.
    """
    level = [payload]
    for _ in range(MAX_JSON_DEPTH):
        deeper = []
        for item in level:
            if isinstance(item, dict):
                deeper.extend(item.values())
            elif isinstance(item, list):
                deeper.extend(item)
        level = [item for item in deeper if isinstance(item, (dict, list))]
        if not level:
            return False
    return True


def _validate(model, payload):
    """ Returns (instance, None) or (None, 400 response). """
    try:
        return model.model_validate(payload), None
    except ValidationError as exc:
        return None, _dump(400, {
            'message': VALIDATION_FAILED, 'details': validation_details(exc)})


def _serialize(result) -> Response:
    if not isinstance(result, OptimizationResult):
        result = OptimizationResult.model_validate(result)
    body = result.model_dump(mode='python')
    text = json.dumps(body, allow_nan=False) + '\n'
    return Response(content=text, media_type='application/json')


def _charge_schedule(solver: SolverFn, lock: threading.Lock,
                     content_type: str, body: bytes):
    payload, error = _parse_json(content_type, body)
    if error is not None:
        return error
    req, error = _validate(OptimizationInput, payload)
    if error is not None:
        return error
    try:
        check_request(req)
    except RequestRejected as exc:
        return _dump(400, exc.body)
    # One solve at a time: it is CPU bound, a second one in parallel
    # would only slow both down (GIL).
    if not lock.acquire(timeout=BUSY_WAIT_SECONDS):
        logger.warning('evcc optimizer request rejected: a solve is running')
        return _dump(503, {'message': BUSY})
    try:
        return _serialize(solver(req))
    except Exception as exc:  # pylint: disable=broad-exception-caught
        # The reason goes to the log only, never to the caller
        logger.error('Optimization failed: %s', exc, exc_info=True)
        return _dump(500, {'message': OPTIMIZATION_FAILED})
    finally:
        lock.release()


def _explain(model, not_configured: str, content_type: str, body: bytes):
    payload, error = _parse_json(content_type, body)
    if error is not None:
        return error
    _, error = _validate(model, payload)
    if error is not None:
        return error
    return _dump(503, {'message': not_configured})


async def read_body(request: Request) -> Optional[bytes]:
    """ The request body, or None when it exceeds MAX_BODY_BYTES.

    Checks the announced Content-Length first and counts the bytes while
    reading, so an oversized body is never buffered completely.
    """
    announced = request.headers.get('content-length')
    if announced is not None and announced.isdigit() \
            and int(announced) > MAX_BODY_BYTES:
        return None
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_BODY_BYTES:
            return None
        chunks.append(chunk)
    return b''.join(chunks)


def _status_phrase(status: int) -> str:
    try:
        return HTTPStatus(status).phrase
    except ValueError:
        return 'Request failed'


def _too_large() -> Response:
    return _dump(413, {'message': 'Request body must not exceed'
                                  f' {MAX_BODY_BYTES} bytes'})


def create_app(solver: SolverFn) -> FastAPI:
    """ Build the application around a solver callable. """
    app = FastAPI(
        title='batcontrol evcc optimizer', docs_url=None, redoc_url=None,
        openapi_url=None)
    solve_lock = threading.Lock()

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(_request: Request, exc: StarletteHTTPException):
        # a fixed text per status, never exc.detail
        text = {404: NOT_FOUND, 405: NOT_ALLOWED}.get(
            exc.status_code, _status_phrase(exc.status_code))
        return _dump(exc.status_code, {'message': text})

    @app.exception_handler(Exception)
    async def _unexpected(_request: Request, exc: Exception):
        # evcc fails on a non-JSON answer: never Starlette's text/plain 500
        logger.error('evcc optimizer API error: %s', exc, exc_info=exc)
        return _dump(500, {'message': INTERNAL_ERROR})

    @app.post('/optimize/charge-schedule')
    async def charge_schedule(request: Request):
        body = await read_body(request)
        if body is None:
            return _too_large()
        return await run_in_threadpool(
            _charge_schedule, solver, solve_lock,
            request.headers.get('content-type', ''), body)

    @app.post('/optimize/explain')
    async def explain(request: Request):
        body = await read_body(request)
        if body is None:
            return _too_large()
        return await run_in_threadpool(
            _explain, ExplainInput, 'Plan explanations are not configured',
            request.headers.get('content-type', ''), body)

    @app.post('/optimize/explain/feedback')
    async def explain_feedback(request: Request):
        body = await read_body(request)
        if body is None:
            return _too_large()
        return await run_in_threadpool(
            _explain, ExplainFeedbackInput,
            'Explanation feedback is not configured',
            request.headers.get('content-type', ''), body)

    @app.get('/optimize/health')
    def health():
        return _dump(200, {
            'status': 'healthy',
            'message': 'EV Charging MILP API is running'})

    return app
