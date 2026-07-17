from __future__ import annotations

import atexit
import ctypes
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import socket
import threading
import xml.etree.ElementTree as ET


MANAGER_IP = "192.168.11.30"
MANAGER_PORT = 3234
POLL_INTERVAL_SECONDS = 300
REQUIRED_CONSECUTIVE_RESULTS = 3

LOG_DIR = Path(__file__).resolve().parent / "logs"
LOG_FILE = LOG_DIR / "3050-sleep-guard.log"
LOG_MAX_BYTES = 1_000_000
LOG_BACKUP_COUNT = 3

JOB_NOT_STARTED = 1
JOB_ACTIVE = 2
ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001


def configure_logging() -> logging.Logger:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("3050_sleep_guard")
    logger.setLevel(logging.INFO)
    if not logger.handlers:
        formatter = logging.Formatter(
            "%(asctime)s %(levelname)s %(message)s"
        )
        file_handler = RotatingFileHandler(
            LOG_FILE,
            maxBytes=LOG_MAX_BYTES,
            backupCount=LOG_BACKUP_COUNT,
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        logger.addHandler(file_handler)

        console_handler = logging.StreamHandler()
        console_handler.setFormatter(formatter)
        logger.addHandler(console_handler)
        logger.propagate = False
    return logger


logger = configure_logging()


class BackburnerJobStateClient:
    """Minimal Backburner Monitor protocol client used by this application."""

    READY_MESSAGE = b"250 backburner 1.0 Ready.\r\n"
    PROMPTS = (b"backburner>", b"backburner(Controller)>")

    def __init__(self, host: str, port: int, timeout: float = 10) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout
        self.session: socket.socket | None = None
        self.buffer = bytearray()

    def __enter__(self) -> "BackburnerJobStateClient":
        self.session = socket.create_connection(
            (self.host, self.port),
            timeout=self.timeout,
        )
        self.session.settimeout(self.timeout)

        ready = self._recv_until(b"\r\n")
        if ready != self.READY_MESSAGE:
            raise ConnectionError(f"Unexpected Backburner greeting: {ready!r}")
        self._recv_prompt()
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        if self.session is not None:
            self.session.close()
            self.session = None

    def _recv_exact(self, size: int) -> bytes:
        if self.session is None:
            raise ConnectionError("Backburner connection is not open")
        while len(self.buffer) < size:
            chunk = self.session.recv(max(4096, size - len(self.buffer)))
            if not chunk:
                raise ConnectionError("Backburner Manager closed the connection")
            self.buffer.extend(chunk)
        result = bytes(self.buffer[:size])
        del self.buffer[:size]
        return result

    def _recv_until(self, delimiter: bytes) -> bytes:
        if self.session is None:
            raise ConnectionError("Backburner connection is not open")
        while delimiter not in self.buffer:
            chunk = self.session.recv(4096)
            if not chunk:
                raise ConnectionError("Backburner Manager closed the connection")
            self.buffer.extend(chunk)
        end = self.buffer.index(delimiter) + len(delimiter)
        result = bytes(self.buffer[:end])
        del self.buffer[:end]
        return result

    def _recv_prompt(self) -> None:
        if self.session is None:
            raise ConnectionError("Backburner connection is not open")
        while True:
            candidate = bytes(self.buffer).strip()
            if candidate in self.PROMPTS:
                self.buffer.clear()
                return
            if candidate and not any(prompt.startswith(candidate) for prompt in self.PROMPTS):
                raise ConnectionError(f"Unexpected Backburner prompt: {candidate!r}")
            chunk = self.session.recv(64)
            if not chunk:
                raise ConnectionError("Backburner Manager closed the connection")
            self.buffer.extend(chunk)

    def get_job_states(self) -> list[int]:
        if self.session is None:
            raise ConnectionError("Backburner connection is not open")

        self.session.sendall(b"get jobhlist\r\n")
        first_response = self._recv_until(b"\r\n")
        parts = first_response.decode("utf-8", errors="replace").split()
        if len(parts) < 2:
            raise ValueError(f"Invalid Backburner response: {first_response!r}")
        if int(parts[0]) != 251:
            raise ConnectionError(
                f"Backburner command failed: {first_response.decode('utf-8', errors='replace').strip()}"
            )

        payload = self._recv_exact(int(parts[1]))
        xml_text = payload.decode("utf-8", errors="strict").rstrip("\x00\r\n")
        root = ET.fromstring(xml_text)
        states: list[int] = []
        for job in root:
            if len(job) < 2 or job[1].text is None:
                raise ValueError("Backburner job entry has no state")
            states.append(int(job[1].text))
        return states


def fetch_actionable_job_count() -> int:
    with BackburnerJobStateClient(MANAGER_IP, MANAGER_PORT) as client:
        states = client.get_job_states()
    return sum(state in (JOB_NOT_STARTED, JOB_ACTIVE) for state in states)


class SleepGuard:
    def __init__(self) -> None:
        self.inhibiting = False
        self.empty_count = 0
        self.failure_count = 0
        self.stop_event = threading.Event()

    def set_inhibiting(self, enabled: bool) -> None:
        flags = ES_CONTINUOUS | ES_SYSTEM_REQUIRED if enabled else ES_CONTINUOUS
        result = ctypes.windll.kernel32.SetThreadExecutionState(flags)
        if result == 0:
            raise ctypes.WinError()
        if enabled != self.inhibiting:
            logger.warning("Sleep inhibition changed to %s", "ON" if enabled else "OFF")
        self.inhibiting = enabled

    def poll_once(self) -> None:
        try:
            actionable = fetch_actionable_job_count()
        except (ConnectionError, OSError, AttributeError, IndexError, TypeError, ValueError) as exc:
            self.failure_count += 1
            self.empty_count = 0
            logger.warning(
                "Manager poll failed (%d/%d): %s",
                self.failure_count,
                REQUIRED_CONSECUTIVE_RESULTS,
                exc,
            )
            if self.failure_count >= REQUIRED_CONSECUTIVE_RESULTS:
                self.set_inhibiting(False)
            return

        self.failure_count = 0
        if actionable > 0:
            self.empty_count = 0
            self.set_inhibiting(True)
        else:
            self.empty_count += 1
            if self.empty_count >= REQUIRED_CONSECUTIVE_RESULTS:
                self.set_inhibiting(False)
        logger.info(
            "Poll succeeded: actionable=%d empty=%d/%d inhibiting=%s",
            actionable,
            self.empty_count,
            REQUIRED_CONSECUTIVE_RESULTS,
            self.inhibiting,
        )

    def run(self) -> None:
        logger.info("3050 sleep guard started; interval=%d seconds", POLL_INTERVAL_SECONDS)
        self.poll_once()
        while not self.stop_event.wait(POLL_INTERVAL_SECONDS):
            self.poll_once()

    def stop(self) -> None:
        self.stop_event.set()
        if self.inhibiting:
            try:
                self.set_inhibiting(False)
            except OSError as exc:
                logger.error("Failed to release sleep inhibition: %s", exc)


def main() -> None:
    guard = SleepGuard()
    atexit.register(guard.stop)
    try:
        guard.run()
    except KeyboardInterrupt:
        logger.info("Interrupted")
    finally:
        guard.stop()


if __name__ == "__main__":
    main()
