""" HTTP routes of the read-only API

Every route in here is a GET. There is no POST, PUT, PATCH or DELETE, and
tests/batcontrol/web/test_readonly.py enforces that: the API reads batcontrol,
it never steers it. Control stays with the MQTT API.

Two routers:
  public_router    - /health only, reachable without a token
  router           - everything else, behind the optional bearer token
"""
import logging
import time
from typing import Any, Dict, Optional

from fastapi import APIRouter, Path, Query, Request

from .models import (
    Battery, Configuration, Current, Decision, DecisionHistory,
    Envelope, ErrorEnvelope, ForecastBundle, ForecastSeries, Health, Inverter, InverterList,
    PeakShavingStatus, PriceStatus, Schedule, SolarMetrics, Status, Version,
)
from .service import HISTORY_MAX, WINDOW_MAX, BatcontrolService

logger = logging.getLogger(__name__)

TAG_META = 'meta'
TAG_STATUS = 'status'
TAG_PRICE = 'price'
TAG_INVERTER = 'inverter'
TAG_FORECAST = 'forecast'
TAG_DECISION = 'decision'
TAG_CONFIG = 'config'

# Default and maximum number of traces returned by the history endpoint. The
# journal keeps 200 by default; a full dump is large, so the default is small.
HISTORY_DEFAULT = 20


def _error_response(description: str) -> Dict[str, Any]:
    """ OpenAPI entry for an error answered with the error envelope. """
    return {'model': ErrorEnvelope, 'description': description}


# Error responses, declared per route so the OpenAPI schema lists exactly the
# codes a route can produce. app.py turns every one of them into the
# ErrorEnvelope shape, including FastAPI's own 401/404/405/422.
UNAUTHORIZED = {401: _error_response(
    'unauthorized: api.auth_token is set and the bearer token is missing'
    ' or wrong.')}
NO_DATA = {503: _error_response(
    'no_data_yet: no control cycle has completed yet, or forecast_expired:'
    ' every slot of the last forecast has passed.')}
NOT_FOUND = {404: _error_response(
    'not_found: the requested resource does not exist (yet).')}
INVALID_QUERY = {422: _error_response(
    'invalid_query: a path or query parameter is out of range or has the'
    ' wrong type.')}

public_router = APIRouter()
router = APIRouter(responses=UNAUTHORIZED)

# REST clients default to the whole horizon - the dashboard wants it - while
# the MCP tools default to 24 hours and page for more.
LIMIT_QUERY = Query(
    None, ge=1, le=WINDOW_MAX,
    description='Maximum number of slots to return. Omit for the whole'
                ' horizon.')
OFFSET_QUERY = Query(
    0, ge=0, le=WINDOW_MAX,
    description='Slot index to start at, for paging through the horizon.')


def now_ms() -> int:
    """ Current server time in epoch milliseconds. """
    return int(time.time() * 1000)


def envelope(data: Any) -> Dict[str, Any]:
    """ Wrap a payload in the common response envelope. """
    return {'ok': True, 'timestamp': now_ms(), 'data': data}


def error_envelope(code: str, detail: str) -> Dict[str, Any]:
    """ The envelope of every non-2xx response. """
    return {'ok': False, 'timestamp': now_ms(), 'error': code,
            'detail': detail}


def service(request: Request) -> BatcontrolService:
    """ The service layer instance attached to the application. """
    return request.app.state.service


@public_router.get(
    '/health',
    response_model=Envelope[Health],
    tags=[TAG_META],
    summary='Liveness of the control loop',
    description='Answers even before the first control cycle has completed,'
                ' so it is usable as a container health check. This is the'
                ' only endpoint that stays reachable without a token when'
                ' api.auth_token is configured.',
)
def get_health(request: Request) -> Dict[str, Any]:
    """ Liveness and freshness of the control loop. """
    return envelope(service(request).health())


@router.get(
    '/version',
    response_model=Envelope[Version],
    tags=[TAG_META],
    summary='Version and runtime identification',
)
def get_version(request: Request) -> Dict[str, Any]:
    """ Version, build and runtime environment. """
    return envelope(service(request).version())


@router.get(
    '/status',
    response_model=Envelope[Status],
    tags=[TAG_STATUS],
    summary='Current control state',
    description='The inverter mode batcontrol has set, who set it, and when'
                ' the next evaluation is due.',
)
def get_status(request: Request) -> Dict[str, Any]:
    """ What batcontrol is doing right now. """
    return envelope(service(request).status())


@router.get(
    '/battery',
    response_model=Envelope[Battery],
    tags=[TAG_STATUS],
    summary='Battery state and limits',
    description='State of charge, capacities and the SoC limits. Values are'
                ' the ones cached by the last control cycle - reading this'
                ' endpoint never queries the inverter.',
)
def get_battery(request: Request) -> Dict[str, Any]:
    """ Battery state and the limits needed to render it. """
    return envelope(service(request).battery())


@router.get(
    '/current',
    responses=NO_DATA,
    response_model=Envelope[Current],
    tags=[TAG_STATUS],
    summary='Current price and SoC in one call',
    description='Convenience endpoint for dashboards: the current price is'
                ' always populated, independent of which decision path ran.'
                ' Returns 503 until the first control cycle has completed.',
)
def get_current(request: Request) -> Dict[str, Any]:
    """ Current price situation plus SoC and its limits. """
    return envelope(service(request).current())


@router.get(
    '/price/status',
    responses=NO_DATA,
    response_model=Envelope[PriceStatus],
    tags=[TAG_PRICE],
    summary='Price statistics for the next 24 hours',
    description='Current price with its rank, cheapest and most expensive'
                ' slot, average and spread over the next 24 hours, per slot at'
                ' the configured resolution. The window is independent of the'
                ' optimizer horizon and cut short where the forecast ends'
                ' (complete=false). Returns 503 until the first control cycle'
                ' has completed.',
)
def get_price_status(request: Request) -> Dict[str, Any]:
    """ Price statistics over the next 24 hours. """
    return envelope(service(request).price_status())


@router.get(
    '/forecast',
    responses={**NO_DATA, **INVALID_QUERY},
    response_model=Envelope[ForecastBundle],
    tags=[TAG_FORECAST],
    summary='All forecast series of the last cycle',
    description='Price, consumption, production and net consumption in one'
                ' response, so a dashboard needs a single request. All series'
                ' share the same slot grid.',
)
def get_forecast(
        request: Request,
        limit: Optional[int] = LIMIT_QUERY,
        offset: int = OFFSET_QUERY,
) -> Dict[str, Any]:
    """ All four forecast series of the last control cycle. """
    return envelope(service(request).forecast_all(limit=limit, offset=offset))


@router.get(
    '/forecast/{series}',
    responses={**NO_DATA, **NOT_FOUND, **INVALID_QUERY},
    response_model=Envelope[ForecastSeries],
    tags=[TAG_FORECAST],
    summary='One forecast series',
    description='`price` is in the configured currency per kWh per slot.'
                ' `consumption`, `production` and `net_consumption` are Wh'
                ' per slot and additionally carry `power_w`, the average'
                ' power over the slot. Negative'
                ' net_consumption means surplus solar energy.',
)
def get_forecast_series(
        request: Request,
        series: str = Path(
            ...,
            description='price, consumption, production or net_consumption',
            examples=['price'],
        ),
        limit: Optional[int] = LIMIT_QUERY,
        offset: int = OFFSET_QUERY,
) -> Dict[str, Any]:
    """ A single forecast series. """
    return envelope(
        service(request).forecast(series, limit=limit, offset=offset))


@router.get(
    '/solar',
    responses=NO_DATA,
    response_model=Envelope[SolarMetrics],
    tags=[TAG_FORECAST],
    summary='Solar surplus indicators',
    description='Whether solar is producing, the expected surplus that does'
                ' not fit into the battery, and how low the battery gets until'
                ' and across the next solar window - derived from the'
                ' forecast in the last control cycle. Returns 503 until the'
                ' logic has run once.',
)
def get_solar(request: Request) -> Dict[str, Any]:
    """ Surplus indicators from the last control cycle. """
    return envelope(service(request).solar())


@router.get(
    '/peak-shaving',
    responses=NO_DATA,
    response_model=Envelope[PeakShavingStatus],
    tags=[TAG_DECISION],
    summary='Peak shaving runtime state',
    description='Whether peak shaving ran in the last cycle, whether evcc'
                ' suspended it, the resulting PV charge limit and the outcome'
                ' of its rules. The parameters are in /config. Returns 503'
                ' until the logic has run once.',
)
def get_peak_shaving(request: Request) -> Dict[str, Any]:
    """ What peak shaving decided in the last cycle. """
    return envelope(service(request).peak_shaving())


@router.get(
    '/schedule',
    responses=NO_DATA,
    response_model=Envelope[Schedule],
    tags=[TAG_FORECAST],
    summary='Schedule preview for the next 24 hours',
    description='The inverter mode the logic is expected to choose in each'
                ' slot and the simulated SoC, from the current SoC on.'
                ' Computed every 15 minutes from the forecast of the last'
                ' control cycle; an ideal battery without losses. Active'
                ' interventions (API mode, evcc, grid charge lock) are'
                ' ignored and listed in `overrides`. Returns 503 until the'
                ' first plan has been computed.',
)
def get_schedule(request: Request) -> Dict[str, Any]:
    """ The 24 h schedule preview. """
    return envelope(service(request).schedule())


@router.get(
    '/inverters',
    response_model=Envelope[InverterList],
    tags=[TAG_INVERTER],
    summary='Inverters by id',
    description='The inverters batcontrol controls. With several inverters'
                ' the other endpoints report them as one battery; use the ids'
                ' here with /inverter/{inverter_id} for a single one.',
)
def get_inverters(request: Request) -> Dict[str, Any]:
    """ The ids of all inverters. """
    return envelope(service(request).inverters())


@router.get(
    '/inverter/{inverter_id}',
    responses={**NO_DATA, **NOT_FOUND, **INVALID_QUERY},
    response_model=Envelope[Inverter],
    tags=[TAG_INVERTER],
    summary='Values of one inverter',
    description='The values the inverter reported in the last control cycle,'
                ' cached by the inverter itself - reading this endpoint never'
                ' queries the inverter. Returns 404 for an unknown id and 503'
                ' before the first read.',
)
def get_inverter(
        request: Request,
        inverter_id: int = Path(
            ..., ge=0, description='Inverter id from /inverters.',
            examples=[0]),
) -> Dict[str, Any]:
    """ One inverter's cached values. """
    return envelope(service(request).inverter(inverter_id))


@router.get(
    '/decision',
    responses=NOT_FOUND,
    response_model=Envelope[Decision],
    tags=[TAG_DECISION],
    summary='Why batcontrol chose the current mode',
    description='The latest decision trace with its decisive step and a'
                ' plain language explanation. The record shapes are'
                ' documented in the decision trace developer docs.',
)
def get_decision(request: Request) -> Dict[str, Any]:
    """ The latest decision trace. """
    return envelope(service(request).decision())


@router.get(
    '/decision/history',
    responses=INVALID_QUERY,
    response_model=Envelope[DecisionHistory],
    tags=[TAG_DECISION],
    summary='Recent decisions',
    description='Traces from the in-memory journal, oldest first. The journal'
                ' is not persisted: it starts empty after a restart.',
)
def get_decision_history(
        request: Request,
        limit: int = Query(
            HISTORY_DEFAULT, ge=1, le=HISTORY_MAX,
            description='Maximum number of traces to return.'),
) -> Dict[str, Any]:
    """ The last decisions from the journal. """
    return envelope(service(request).decision_history(limit=limit))


@router.get(
    '/config',
    response_model=Envelope[Configuration],
    tags=[TAG_CONFIG],
    summary='Runtime parameters',
    description='The parameters that explain batcontrol\'s behaviour. This is'
                ' an explicit allow-list of runtime values, not a dump of the'
                ' configuration file: inverter passwords, tariff tokens and'
                ' MQTT credentials are not reachable from here.',
)
def get_config(request: Request) -> Dict[str, Any]:
    """ Runtime parameters, never credentials. """
    return envelope(service(request).configuration())
