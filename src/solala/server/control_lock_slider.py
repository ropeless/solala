from nicegui.element import Element
from nicegui.events import GenericEventArguments

from solala.server.page_session import PageSession


class ControlLockSlider(Element, component='control_lock_slider.js'):
    """
    Display the server's control lock and forward lock requests from clicks and
    swipes to the page session.
    """

    def __init__(self, session: PageSession) -> None:
        super().__init__()
        self._session = session
        self.on('lock-request', self._on_lock_request)
        session.add_control_lock_listener(self._show_locked)

    def _on_lock_request(self, event: GenericEventArguments) -> None:
        """
        Forward a boolean lock state to the page session for validation and application.

        Args:
            event: The slider's request carrying the desired lock state.
        """
        if isinstance(event.args, bool):
            self._session.set_controls_locked(event.args)

    def _show_locked(self, locked: bool) -> None:
        """
        Move the slider to the position confirmed by the GUI server.
        """
        self.props['locked'] = locked
