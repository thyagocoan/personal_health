"""Off switches for sending the owner's own data to a hosted model (HEALTH_PAGE_AND_CHAT §9.7, M4).

Two controls, both checked on the server for every request that would share owner data:

- `OwnerDataSwitch`: `chat.owner_data_enabled` in `<profile>\\storage\\research-ui.json`. The
  file is re-read on each check, cached by its modification time and size, so turning the
  switch off takes effect on the next request with no restart. A file that is missing, cannot
  be read or does not parse means **off**.
- `StopLatch`: **Stop all sharing now** (`POST /v1/research/stop-sharing`). Without a
  persistence hook it is one-way and in memory: once stopped it stays stopped until the
  dashboard process restarts. With the hook Ask me wires (ASK_ME M2, ASKME-08/09) the stop is
  also written to `health.sharing_state`, survives a restart, and is cleared only by the Ask me
  resume route (`resume()`). `LATCH` is the process's latch; the research chat, the journal
  items, both nutrition AI features and Ask me check this same object.

Phase B is not built (CHATB-03/05). Until it is, every request carrying owner data is refused
whatever the switch says; these controls are in place so the later paths only add to them.

This module reads only research-ui.json (through `config.load_ui`) and imports nothing that
reaches clinical records, the profile store or Apple Health data (RT3).
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from pathlib import Path

from . import config

SHARING_STOPPED = "sharing_stopped"
OWNER_DATA_OFF = "owner_data_off"


class LatchNotPersisted(RuntimeError):
    """`resume()` on a latch with no persistence hook: nothing can record the resume."""


class StopLatch:
    """The stop latch. `stop()` sets it at once; only `resume()` clears it (M2, ASK_ME §8.1).

    `persist` (ASK_ME M2, ASKME-08) is an optional hook ``persist(stopped: bool) -> None`` that
    writes the state where a restart finds it (`health.sharing_state` through
    `AskMeStore.set_sharing`, wired by the dashboard, ASKME-09). Without a hook the latch is
    in memory only and cannot be resumed, as before. The latch never imports a store.

    - `stop()` sets the latch first, then calls the hook. A hook failure leaves the latch set
      (fail closed) and is reported by the return value, never raised.
    - `resume()` calls the hook first and clears the latch only after it returned, so a resume
      that could not be recorded changes nothing. Only the Ask me resume route calls it, after
      the owner's typed confirmation.
    - `load(stopped)` applies the persisted state at start-up; None (unreadable) means stopped
      (N3). It never clears a latch that is already set.
    """

    def __init__(self, persist: Callable[[bool], None] | None = None) -> None:
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._persist = persist

    @property
    def stopped(self) -> bool:
        return self._event.is_set()

    @property
    def persistent(self) -> bool:
        return self._persist is not None

    def set_persistence(self, persist: Callable[[bool], None] | None) -> None:
        with self._lock:
            self._persist = persist

    def load(self, stopped: bool | None) -> None:
        if stopped is not False:
            self._event.set()

    def stop(self) -> bool:
        """Stop now. Returns False when the persistence hook failed (the latch stays set)."""
        self._event.set()  # at once, before waiting for a resume in progress
        with self._lock:
            # Set again under the lock: a resume that held it may have cleared the first set.
            self._event.set()
            if self._persist is None:
                return True
            try:
                self._persist(True)
            except Exception:  # noqa: BLE001 - the stop holds in memory; the cause is dropped
                return False
            return True

    def resume(self) -> None:
        """Clear the latch after the hook recorded the resume. Raises `LatchNotPersisted`
        without a hook; a hook failure propagates and the latch stays set."""
        with self._lock:
            persist = self._persist
            if persist is None:
                raise LatchNotPersisted("the stop latch has no persistence hook")
            persist(False)
            self._event.clear()

    def __repr__(self) -> str:
        return f"StopLatch(stopped={self.stopped})"


#: The dashboard process's latch, shared by every feature that can send owner data.
LATCH = StopLatch()


def _stamp(path: Path) -> tuple[int, int] | None:
    try:
        info = path.stat()
    except OSError:
        return None
    return (info.st_mtime_ns, info.st_size)


class OwnerDataSwitch:
    """`chat.owner_data_enabled`, re-read per check (mtime cache), with the stop latch.

    `refusal()` is None only while the latch is not set and the file turns the switch on;
    otherwise it is the fixed 403 code to answer with.
    """

    def __init__(
        self, profile: Path, *, checkout: Path = config.CHECKOUT, latch: StopLatch = LATCH
    ) -> None:
        self.profile = Path(profile)
        self.latch = latch
        self._checkout = checkout
        self._lock = threading.Lock()
        self._stamp: tuple[int, int] | None = None
        self._value = False

    def configured(self) -> bool:
        """The switch as the file says now; any missing, unreadable or invalid file is off.

        The stamp is taken from the file `config.load_ui` reads: `config-ui/research-ui.json`
        in container mode (CONT-08c), `<profile>\\storage\\research-ui.json` on the host.
        """
        if config.container_mode():
            path = Path(config.CONTAINER.ui_config) / config.UI_CONFIG_FILE
        else:
            path = config.ui_config_path(self.profile)
        stamp = _stamp(path)
        with self._lock:
            if stamp is None:
                self._stamp, self._value = None, False
                return False
            if stamp == self._stamp:
                return self._value
            try:
                loaded = config.load_ui(self.profile, checkout=self._checkout)
                value = loaded.chat.owner_data_enabled is True
            except Exception:  # noqa: BLE001  read or parse error: off, and the cause is dropped
                value = False
            self._stamp, self._value = stamp, value
            return value

    def refusal(self) -> str | None:
        if self.latch.stopped:
            return SHARING_STOPPED
        if not self.configured():
            return OWNER_DATA_OFF
        return None

    def allowed(self) -> bool:
        return self.refusal() is None
