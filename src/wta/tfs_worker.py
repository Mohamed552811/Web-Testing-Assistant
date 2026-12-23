"""Runs one piece of TFS work outside the UI thread and reports back with signals."""

import threading
from collections.abc import Callable

from PySide6.QtCore import QObject, Signal

from wta.tfs.client import TfsError

UNEXPECTED = "The server's answer was not in the expected form."


class TfsWorker(QObject):
    progress = Signal(object)
    done = Signal(str, object, object)  # what was asked, the result (None after an error), TfsError or None

    def __init__(self) -> None:
        super().__init__()
        self.stop = threading.Event()

    def start(self, name: str, work: Callable[[], object]) -> None:
        self.stop.clear()

        def guarded() -> None:
            result, error = None, None
            try:
                result = work()
            except TfsError as exc:
                error = exc
            except (KeyError, TypeError, AttributeError, ValueError, IndexError):
                error = TfsError(200, UNEXPECTED)
            try:
                self.done.emit(name, result, error)
            except RuntimeError:  # the app closed meanwhile
                pass
        threading.Thread(target=guarded, daemon=True).start()