"""
Fetch Amber tariffs and demand-window information for a configured site.
"""

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, date
from typing import Literal, Self

import httpx

from solala.delegates.power_pricer.power_pricer import PossibleDemandWindow, PowerPricer, Price
from solala.utils.json_extras import JSONDict, json_dict
from solala.utils.type_extras import check_str, check_num, check_bool

API = 'https://api.amber.com.au/v1'
_SITE_LOOKUP_TIMEOUT = 5.0


@dataclass
class _ChannelPair:
    general: JSONDict
    feed_in: JSONDict


type _PriceExtract = Callable[[JSONDict], float]


class AmberPowerPricer(PowerPricer):
    """
    Retrieves electricity prices and tariff information from the Amber API.
    """

    def __init__(self, api_token: str, nmi: str) -> None:
        """
        Store the Amber connection settings for asynchronous preparation.

        Args:
            api_token: Amber API authentication token (secret information).
            nmi: National Metering Identifier of the site to retrieve.
        """
        self._client: httpx.AsyncClient | None = None
        self._api_token: str = api_token
        self._nmi: str = nmi
        self._site_id: str | None = None

    async def prepare(self) -> None:
        """
        Open the HTTP client and discover the Amber site within a fixed deadline.

        The caller owns close before calling this method. Certificate loading
        runs outside the event loop and completes before the client is created.
        """
        trust_context = await asyncio.to_thread(httpx.create_ssl_context)
        client = httpx.AsyncClient(verify=trust_context)
        self._client = client
        async with asyncio.timeout(_SITE_LOOKUP_TIMEOUT):
            self._site_id = await self._get_site_id(client)

    async def __aenter__(self) -> Self:
        """
        Prepare the pricer for standalone use and release it if preparation fails.
        """
        try:
            await self.prepare()
        except (Exception, asyncio.CancelledError) as error:
            try:
                await self.close()
            except Exception as close_error:
                error.add_note(f'Failed to close prepared Amber client: {close_error!r}')
            raise
        return self

    @property
    def nmi(self) -> str:
        """
        Get the National Metering Identifier of the configured site.
        """
        return self._nmi

    @property
    def site_id(self) -> str:
        """
        Get the Amber identifier of the configured site, for the configured NMI.
        """
        site_id = self._site_id
        if site_id is None:
            raise RuntimeError('Amber site discovery has not finished')
        return site_id

    def get_connection_info(self) -> JSONDict:
        return {
            'connection': 'Amber',
            'nmi': self._nmi,
            'site': self.site_id,
        }

    async def close(self) -> None:
        """
        Release the HTTP client even if site discovery did not finish.
        """
        client = self._client
        if client is not None:
            await client.aclose()
            self._client = None

    async def get_price(self) -> Price:
        response = await self._get(5, 0)
        return _parse_response(response, _get_perKwh)[0]

    async def get_price_forecast(self, count: int) -> list[Price]:
        if count < 1:
            raise ValueError('Count must be positive')
        response = await self._get(30, count - 1)
        return _parse_response(response, _get_predicted)

    async def get_demand_window(self, day: date) -> PossibleDemandWindow:
        """
        Look up the site's demand interval for the requested date in Amber's pricing data.
        """
        day_str: str = f'{day.year:04d}-{day.month:02d}-{day.day:02d}'

        url = f'{API}/sites/{self.site_id}/prices'
        headers = {
            'accept': 'application/json',
            'Authorization': f'Bearer {self._api_token}'
        }
        params = {
            'startDate': day_str,
            'endDate': day_str,
            'resolution': '30',
        }
        response = await self._require_client().get(url, headers=headers, params=params)
        if response.status_code != httpx.codes.OK:
            raise IOError(f'error accessing Amber prices: {response}')

        prices: list[Price] = [
            price for price in _parse_response(response.json(), _get_no_price)
            if price.tariff_demand_window
        ]
        if len(prices) == 0:
            return None
        else:
            return prices[0].start_time, prices[-1].end_time

    async def _get_site_id(self, client: httpx.AsyncClient) -> str:
        """
        Fetch the site identifier that matches the configured NMI.
        """
        response = await client.get(
            f'{API}/sites',
            headers={'accept': 'application/json', 'Authorization': f'Bearer {self._api_token}'},
            timeout=_SITE_LOOKUP_TIMEOUT,
        )
        response.raise_for_status()
        for site in response.json():
            if site['nmi'] == self._nmi:
                return check_str(site['id'])
        raise ValueError(f'NMI not found in sites: {self._nmi!r}')

    async def _get(self, resolution: Literal[5, 30], forecasts: int) -> JSONDict:
        """
        Retrieve current and forecast prices from the Amber API.

        Args:
            resolution: Pricing interval in minutes (5 or 30).
            forecasts: Number of forecast intervals to request after the current
                interval.

        Returns:
            The API response containing the price channels.

        Raises:
            IOError: If the API request fails.
        """
        url = f'{API}/sites/{self.site_id}/prices/current'
        headers = {
            'accept': 'application/json',
            'Authorization': f'Bearer {self._api_token}'
        }
        params = {
            'previous': 0,
            'next': forecasts,
            'resolution': resolution,
        }

        response = await self._require_client().get(url, headers=headers, params=params)
        if response.status_code != httpx.codes.OK:
            raise IOError(f'error accessing Amber prices: {response}')
        return response.json()

    def _require_client(self) -> httpx.AsyncClient:
        """
        Return the HTTP client for live price requests.
        """
        client = self._client
        if client is None:
            raise RuntimeError('Amber HTTP client is not open')
        return client


def _parse_response(response_json: Sequence[JSONDict], price_f: _PriceExtract) -> list[Price]:
    """
    Parse Amber price channels into chronologically ordered prices.

    Channels are paired by their start time. Each interval must contain one
    general channel and one feed-in channel.

    Args:
        response_json: Price channel records returned by the Amber API.
        price_f: Function used to extract a price from a channel.

    Returns:
        Prices ordered by interval start time.

    Raises:
        IOError: If an interval contains duplicate channels or is missing either
            channel type.
    """
    # Parse the response
    parsed: dict[datetime, _ChannelPair] = {}
    for channel in response_json:
        start_time = _get_datetime(check_str(channel['startTime']))
        pair = parsed.get(start_time)
        if pair is None:
            pair = _ChannelPair({}, {})
            parsed[start_time] = pair

        channel_type: str = check_str(channel['channelType'])
        if channel_type == 'general':
            if len(pair.general) == 0:
                pair.general = channel
            else:
                raise IOError(f'duplicate general channel: {start_time}')
        elif channel_type == 'feedIn':
            if len(pair.feed_in) == 0:
                pair.feed_in = channel
            else:
                raise IOError(f'duplicate feed-in channel: {start_time}')

    result: list[Price] = [
        _make_price(start_time, pair, price_f)
        for start_time, pair in sorted(parsed.items())
    ]
    return result


def _make_price(start_time: datetime, channel_pair: _ChannelPair, price_f: _PriceExtract) -> Price:
    """
    Create a Price from a pair of contemporary Amber price channels.

    Args:
        start_time: Start of the pricing interval.
        channel_pair: General and feed-in channel data for the interval.
        price_f: Function used to extract a price from a channel.

    Returns:
        The price for the interval, including tariff information.

    Raises:
        IOError: If either channel is missing.
    """
    general: JSONDict = channel_pair.general
    feed_in: JSONDict = channel_pair.feed_in
    if len(general) == 0:
        raise IOError(f'no general channel found: {start_time}')
    if len(feed_in) == 0:
        raise IOError(f'no feed-in channel found: {start_time}')
    tariff_info: JSONDict = json_dict(general['tariffInformation'])

    estimate: bool = True if 'estimate' not in general else check_bool(general['estimate'])

    renewables: float = check_num(general['renewables'])
    renewables = max(0.0, min(renewables, 100.0))  # clamp renewables to 0-100 due to API limitations

    return Price(
        start_time=start_time,
        end_time=_get_datetime(check_str(general['endTime'])),
        renewables=renewables,
        buy_price=price_f(general),
        feed_in_price=-price_f(feed_in),
        is_estimate=estimate,
        tariff_period=check_str(tariff_info['period']),
        tariff_season=check_str(tariff_info['season']),
        tariff_demand_window=check_bool(tariff_info['demandWindow']),
    )


def _get_no_price(_: JSONDict) -> float:
    """
    Return zero when a price value is not required.
    """
    return 0.0


def _get_perKwh(data: JSONDict) -> float:
    """
    Extract the per-kWh price from an Amber channel.

    Args:
        data: Amber price channel data.

    Returns:
        The per-kWh price.
    """
    return check_num(data['perKwh'])


def _get_predicted(data: JSONDict) -> float:
    """
    Extract the predicted price from an Amber channel when available.

    Falls back to the per-kWh price if the advanced prediction is unavailable.

    Args:
        data: Amber price channel data.

    Returns:
        The predicted or fallback per-kWh price.
    """
    try:
        return check_num(json_dict(data['advancedPrice'])['predicted'])
    except (KeyError, ValueError, TypeError):
        return _get_perKwh(data)


def _get_datetime(date_str: str) -> datetime:
    """
    Parse an Amber price interval boundary at whole-minute precision.

    Truncate seconds and fractional seconds before converting to the local
    timezone so a price interval can include its scheduled start minute.

    Args:
        date_str: ISO-formatted datetime string.

    Returns:
        The parsed datetime in the local timezone.
    """
    return datetime.fromisoformat(date_str).replace(second=0, microsecond=0).astimezone()
