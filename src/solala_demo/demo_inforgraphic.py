"""
Demonstrate rendering the Solala power flow infographic.
"""

from pathlib import Path

from solala.utils.local_config_help import config
from solala.server.infographic import Infographic


def main() -> None:
    """
    Render the sample power and pricing values as an infographic.
    """
    infographic = Infographic()
    infographic.make(
        state_of_charge=50,
        battery_power=321,
        grid_power=456,
        house_power=768,
        solar_power=981,
        power_scale=100,
        buy_price=14.3,
        feed_in_price=12.5,
        renewables=12,
        is_estimate=False,
        is_demand_window=False,
    )

    file_path: Path = config.OUT / 'infographic.svg'
    infographic.canvas.save_svg(file_path)


if __name__ == '__main__':
    main()
