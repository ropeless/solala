"""Launch connection demos on the loopback interface with disposable settings."""

from collections.abc import Callable
from unittest.mock import patch

from nicegui import ui
from nicegui.element import Element

from solala.constants import Constants
from solala.server import server
from solala.server import server_gui
from solala.server.page_session import PageSession
from solala.settings import Settings
from solala.utils.local_config_help import config
from solala_demo.log import configure_logger


def run_connection_demo(title: str, settings: Settings, controls: Callable[[], None]) -> None:
    """
    Serve the dashboard with a demo control card above the live Connection report.
    """
    connection_tab = next(tab for tab in server_gui._TABS if tab.name == 'Connection')
    build_report = connection_tab.builder

    def build_card() -> None:
        """
        Build the same controls wherever the operator opens them.
        """
        with ui.card().classes('w-full'):
            ui.label(title).classes('dashboard-card-title')
            controls()

    async def build_connection_demo(container: Element, session: PageSession) -> None:
        """
        Build demo controls and hand the live report to its normal page builder.
        """
        with container:
            build_card()
        await build_report(container, session)

    @ui.page('/connection-demo')
    def standalone_controls() -> None:
        """
        Keep the standalone control page available at its original URL.
        """
        ui.link('Open the dashboard', '/', new_tab=True)
        build_card()

    configure_logger(level=config.APP_LOG_LEVEL)
    Constants.APP_NAME += f' ***CONNECTION DEMO: {title}***'
    with patch.object(connection_tab, 'builder', build_connection_demo):
        watchdog = server.run_server(
            host='127.0.0.1',
            port=config.SERVER_PORT,
            settings=settings,
            force_settings=True,
            database_write=False,
            solala_storage_secret=config.SOLALA_STORAGE_SECRET,
        )
    watchdog.cancel()
