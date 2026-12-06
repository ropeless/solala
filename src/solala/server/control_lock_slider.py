from nicegui.element import Element
from nicegui.events import GenericEventArguments

from solala.server.page_session import PageSession


class ControlLockSlider(Element, component='control_lock_slider.js'):
    """
    Display the server's control lock and submit completed horizontal gestures.
    """

    def __init__(self, session: PageSession) -> None:
        super().__init__()
        self._session = session
        self.on('swipe', self._on_swipe)
        session.add_control_lock_listener(self._show_locked)

    def _on_swipe(self, event: GenericEventArguments) -> None:
        """
        Ask the page session to apply the lock state requested by a swipe.
        """
        if isinstance(event.args, bool):
            self._session.set_controls_locked(event.args)

    def _show_locked(self, locked: bool) -> None:
        """
        Move the slider to the position confirmed by the GUI server.
        """
        self.props['locked'] = locked
