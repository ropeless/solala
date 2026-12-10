"""
Build chart series and options for the power, price, energy, and charge views.
"""

from abc import abstractmethod, ABC
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime

import numpy as np
from nicegui import ui, events

from solala.constants import Units, GUI_TIME_FORMAT
from solala.delegates.power_pricer.power_pricer import PossibleDemandWindow
from solala.server.css_colours import Colours, rgba
from solala.server.graph_interpolator import GraphingInterpolator
from solala.utils.json_extras import JSONDict, JSONValue

LINE_WIDTH: float = 1.75
DASHED = [3, 3]


@dataclass
class SeriesData:
    """
    Hold chart series and an optional demand-window interval.
    The series are coindexed with their corresponding definitions in the NiceGui EChart.
    The data points of each series are coindexed with the x-axis timestamps.

    Attributes:
        data: One sequence of graph values for each configured chart series.
        demand_window: Optional interval to highlight on the chart.
    """
    data: Sequence[list[float | int]]
    demand_window: PossibleDemandWindow = None


class SolalaChart(ABC):
    """
    Provide common ECharts configuration and updates for Solala charts.

    Subclasses define their series configuration and implement
    `_get_series_data()` to supply values in the same series order.
    """

    def __init__(
            self,
            name: str,
            units: str,
            series: list[JSONDict],
            demand_window_colour: str = '',
            show_legend: bool = True,
            selected_series: dict[str, bool] | None = None,
            on_legend_change: Callable[[str, dict[str, bool]], Awaitable[None]] | None = None,
    ) -> None:
        """
        Create a chart with the supplied series and display options.

        Args:
            name: Name displayed above the vertical axis.
            units: Units shown in the axis title and tooltips.
            series: ECharts series definitions in display order.
            demand_window_colour: CSS colour for a highlighted demand window.
            show_legend: Whether to reserve space and display a legend.
            selected_series: Previously selected legend entries.
            on_legend_change: Callback to propagate legend changes.
        """
        options: dict[str, JSONValue] = {
            'backgroundColor': 'transparent',
            'tooltip': _graph_tooltip(units),
            'grid': _grid(legend_space=show_legend),
            'xAxis': _x_axis(),
            'yAxis': _y_axis(name, units),
            'series': series,
        }
        if show_legend:
            options['legend'] = _legend(selected_series)
        self.chart = ui.echart(options).classes('w-full')
        if show_legend and on_legend_change is not None:
            callback: Callable[[str, dict[str, bool]], Awaitable[None]] = on_legend_change

            async def legend_changed(event: events.GenericEventArguments) -> None:
                selected: dict[str, bool] = event.args['selected']
                await callback(name, selected)

            self.chart.on('chart:legendselectchanged', legend_changed)
        self.demand_window_colour = demand_window_colour

    def set_selected_series(self, selections: dict[str, bool]) -> None:
        """
        Synchronise this chart's legend with other carousel slides.
        """
        if 'legend' in self.chart.options:
            self.chart.options['legend']['selected'] = selections.copy()
            self.chart.update()

    def update(self, data: GraphingInterpolator) -> None:
        """
        Refresh chart timestamps, series values, and demand-window shading.

        Args:
            data: Interpolated data for the selected day.

        Raises:
            RuntimeError: If the number of returned data series differs from
                the configured ECharts series count.
        """
        series = self.chart.options['series']
        timestamps = [timestamp.strftime(GUI_TIME_FORMAT) for timestamp in data.timestamps]

        self.chart.options['xAxis']['data'] = timestamps

        series_data: SeriesData = self._get_series_data(data)
        if len(series_data.data) != len(series):
            raise RuntimeError('Wrong number of series provided')

        with self.chart.client:
            for s, d in zip(series, series_data.data):
                s['data'] = d

            # Configure the demand window
            if series_data.demand_window is not None:
                series[0]['markArea'] = _demand_window(*series_data.demand_window, colour=self.demand_window_colour)
            else:
                series[0]['markArea'] = None

            self.chart.update()

    @abstractmethod
    def _get_series_data(self, data: GraphingInterpolator) -> SeriesData:
        """
        Supply values coindexed with the chart's configured series.

        Args:
            data: Interpolated measurements and forecasts.

        Returns:
            Chart series values and an optional demand window.
        """
        ...


class EnergyChart(SolalaChart):
    """
    Display accumulated solar, grid, and battery energy with a forecast.
    """

    def __init__(
            self,
            colours: Colours,
            selected_series: dict[str, bool] | None = None,
            on_legend_change: Callable[[str, dict[str, bool]], Awaitable[None]] | None = None,
    ) -> None:
        """
        Configure the measured and forecast energy series on the daily chart.
        """
        super().__init__(
            'Energy',
            Units.KILOWATT_HOURS,
            [
                _create_series('Solar', colours.sun),
                _create_series('Forecast', colours.sun, DASHED, 0),
                _create_series('Import', colours.grid),
                _create_series('Export', colours.inverter),
                _create_series('Charge', colours.battery_charge),
                _create_series('Discharge', colours.battery),
            ],
            selected_series=selected_series,
            on_legend_change=on_legend_change,
        )

    def _get_series_data(self, data: GraphingInterpolator) -> SeriesData:
        return SeriesData(
            data=(
                data.accumulated_solar_energy,
                data.forecast_accumulated_solar_energy,
                data.accumulated_grid_energy_import,
                data.accumulated_grid_energy_export,
                data.accumulated_battery_energy_charge,
                data.accumulated_battery_energy_discharge,
            )
        )


class PowerChart(SolalaChart):
    """
    Display instantaneous solar, grid, battery, and house power.
    """

    def __init__(
            self,
            colours: Colours,
            selected_series: dict[str, bool] | None = None,
            on_legend_change: Callable[[str, dict[str, bool]], Awaitable[None]] | None = None,
    ) -> None:
        """
        Configure the measured and forecast power series on the daily chart.
        """
        super().__init__(
            'Power',
            Units.KILOWATTS,
            [
                _create_series('Solar', colours.sun),
                _create_series('Forecast', colours.sun, DASHED, 0),
                _create_series('Grid', colours.grid),
                _create_series('Battery', colours.battery),
                _create_series('House', colours.house),
            ],
            selected_series=selected_series,
            on_legend_change=on_legend_change,
        )

    def _get_series_data(self, data: GraphingInterpolator) -> SeriesData:
        return SeriesData(
            data=(
                data.instantaneous_solar_power,
                data.forecast_solar_power,
                data.instantaneous_grid_power,
                data.instantaneous_battery_power,
                data.instantaneous_house_power,
            )
        )


class PriceChart(SolalaChart):
    """
    Display actual and forecast electricity prices with demand-window shading.

    Forecast values are hidden wherever corresponding actual prices exist.
    """

    def __init__(self, colours: Colours) -> None:
        super().__init__(
            'Price',
            Units.PRICE_CENTS,
            [
                _create_series('Buy', colours.grid_import),
                _create_series('Feed-in', colours.grid_export, area_alpha=0),
                _create_series('Buy Forecast', colours.grid_import, DASHED, 0),
                _create_series('Feed-in Forecast', colours.grid_export, DASHED, 0),
            ],
            demand_window_colour=colours.demand_window,
            show_legend=False,
        )

    def _get_series_data(self, data: GraphingInterpolator) -> SeriesData:
        """
        Assemble measured and forecast tariff series with the demand interval.
        """
        buy_price = data.buy_price
        feed_in_price = data.feed_in_price
        forecast_buy_price = data.forecast_buy_price
        forecast_feed_in_price = data.forecast_feed_in_price

        for actual_prices, forecast_prices in ((buy_price, forecast_buy_price), (feed_in_price, forecast_feed_in_price)):
            for index in range(min(len(actual_prices), len(forecast_prices))):
                if np.isfinite(actual_prices[index]):
                    forecast_prices[index] = np.nan

        return SeriesData(
            data=(
                buy_price,
                feed_in_price,
                forecast_buy_price,
                forecast_feed_in_price,
            ),
            demand_window=data.demand_window,
        )


class ChargeChart(SolalaChart):
    """
    Plot battery state of charge as a percentage.
    """

    def __init__(self, colours: Colours) -> None:
        super().__init__(
            'Charge',
            Units.PERCENT,
            [_create_series('Charge', colours.battery)],
            show_legend=False,
        )

    def _get_series_data(self, data: GraphingInterpolator) -> SeriesData:
        return SeriesData(data=(data.battery_charge,))


# ====================================================================
#  Support functions
# ====================================================================


def _demand_window(start: datetime, end: datetime, colour: str) -> JSONDict:
    """
    Build an ECharts mark-area definition for a demand-window interval.
    """
    return {
        'silent': True,
        'itemStyle': {
            'color': rgba(colour),
            'borderColor': rgba(colour, alpha=0.2),
            'borderWidth': 1,
            'borderType': 'solid',

        },
        'label': {
            'show': True,
            'position': 'insideTop',
            'color': colour,
            'fontSize': 12,
            'formatter': 'demand',
        },
        'data': [
            [
                {'xAxis': start.strftime(GUI_TIME_FORMAT)},
                {'xAxis': end.strftime(GUI_TIME_FORMAT)},
            ],
        ],
    }


def _create_series(
        name: str,
        colour: str,
        line_type: str | list[int] = 'solid',
        area_alpha: float = 0.1,
) -> JSONDict:
    """
    Create an EChart line series with optional area fill.

    The standard measured series uses a solid line and a faint area fill.
    Supply an alpha of zero to display the line alone.
    """
    options: dict[str, JSONValue] = {
        'name': name,
        'type': 'line',
        'data': [],
        'smooth': 0.25,
        'showSymbol': False,
        'color': colour,
        'lineStyle': {
            'width': LINE_WIDTH,
            'color': colour,
            'type': line_type,
        },
    }
    if area_alpha > 0:
        options['areaStyle'] = {'color': rgba(colour, area_alpha)}

    return options


def _graph_tooltip(units: str) -> JSONDict:
    """
    Configure an axis tooltip that formats finite values to two decimals.
    """
    return {
        'trigger': 'axis',
        ':formatter': """(params) => {
        let result = 'Time: ' + params[0].axisValueLabel;

        params.forEach(item => {
            const value = Number(item.value);

            if (item.value == null || !Number.isFinite(value)) {
                return;
            }

            result += '<br/>' +
                item.marker +
                item.seriesName + ': ' +
                value.toFixed(2) + '""" + units + """';
        });

        return result;
    }"""
    }


def _grid(legend_space: bool) -> JSONDict:
    """
    Configure chart margins, optionally allowing extra top space for a legend.
    """
    return {
        'left': 0,
        'right': 0,
        'top': 85 if legend_space else 40,
        'bottom': 40,
        'containLabel': True,
    }


def _legend(selected_series: dict[str, bool] | None) -> dict[str, JSONValue]:
    """
    Configure a horizontal chart legend.
    """
    return {
        'type': 'plain',
        'top': 0,
        'left': 10,
        'right': 0,
        'orient': 'horizontal',
        'width': 'auto',
        'itemGap': 15,
        'textStyle': {
            'color': '#888',
            'fontSize': 12
        },
        'selected': {} if selected_series is None else selected_series.copy(),
    }


def _x_axis() -> JSONDict:
    """
    Configure a category axis used for formatted time labels.
    """
    return {
        'type': 'category',
        'boundaryGap': False,
        'data': [],
        'axisLine': {
            'lineStyle': {'color': '#888'}
        },
        'axisTick': {'show': False},
        'axisLabel': {
            'color': '#888',
            'fontSize': 11
        }
    }


def _y_axis(name: str, units: str) -> JSONDict:
    """
    Configure the numeric axis and its units.
    """
    return {
        'type': 'value',
        'name': f'{name} ({units.strip()})',
        'nameTextStyle': {
            'color': '#888',
            'align': 'left'
        },
        'axisLabel': {
            'color': '#888',
            'fontSize': 11
        },
        'splitLine': {
            'lineStyle': {
                'color': '#888',
                'opacity': 0.2,
                'type': 'dashed'
            }
        }
    }
