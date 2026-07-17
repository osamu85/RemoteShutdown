from __future__ import annotations

import atexit
import json
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import socket
import threading
import time
from datetime import datetime, timezone
from urllib import error, request
import xml.etree.ElementTree as ET

import secrets
import subprocess
import sys

from flask import Flask, jsonify, request as flask_request

app = Flask(__name__)

LISTEN_HOST = "0.0.0.0"
LISTEN_PORT = 8765

# Keep the shutdownServer.py authorization behavior for this PC's shutdown.
API_TOKEN = "PCshutdown_2026_K8m2V9x4Q7r1N6z3"
ALLOWED_IPS = {
    "192.168.11.160",
}

MANAGER_IP = "192.168.11.30"
MANAGER_PORT = 3234
POLL_INTERVAL_SECONDS = 120
REQUIRED_CONSECUTIVE_RESULTS = 3
REMOTE_SHUTDOWN_RETRY_INTERVAL_SECONDS = 60
REMOTE_SHUTDOWN_ATTEMPTS = 3

SERVER_3050_NAME = "3050-server"
SERVER_3050_BACKBURNER_NAME = "3050server"
SERVER_3050_IP = "192.168.13.12"
SERVER_3050_STATUS_URL = "http://192.168.13.12:8765/status"
SERVER_3050_WAKE_API_URL = "http://192.168.13.10:65009/api/v1/wake/3050-server"
SERVER_3050_WOL_COOLDOWN_SECONDS = 600

REMOTE_PC_API_PORT = 8765
REMOTE_PC_API_TOKEN = "PCshutdown_2026_K8m2V9x4Q7r1N6z3"
RENDER_SERVERS = (
    ("render29", "192.168.11.29"),
    ("render32", "192.168.11.32"),
    ("render33", "192.168.11.33"),
    ("render38", "192.168.11.38"),
    ("render40", "192.168.11.40"),
)
# These machines must never receive an automatic remote shutdown request.
AUTO_SHUTDOWN_EXCLUDED_IPS = {
    MANAGER_IP,              # Shut down locally, after all render PCs are off.
    SERVER_3050_IP,          # 3050Server (primary address)
    "192.168.11.162",       # 3050Server (secondary address)
}

APPLICATION_DIR = (
    Path(sys.executable).resolve().parent
    if getattr(sys, "frozen", False)
    else Path(__file__).resolve().parent
)
LOG_DIR = APPLICATION_DIR / "logs"
LOG_FILE = LOG_DIR / "manager-automation.log"
LOG_MAX_BYTES = 1_000_000
LOG_BACKUP_COUNT = 3

JOB_COMPLETED = 0
JOB_NOT_STARTED = 1
JOB_ACTIVE = 2
JOB_SUSPENDED = 3


def configure_logging() -> logging.Logger:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("manager_automation")
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)
    formatter = logging.Formatter(
        "%(asctime)s %(levelname)s %(threadName)s %(message)s"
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


def utc_now_text() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def request_3050_wake() -> dict:
    req = request.Request(
        url=SERVER_3050_WAKE_API_URL,
        data=b"{}",
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with request.urlopen(req, timeout=5) as response:
            body = response.read().decode("utf-8", errors="replace")
            if not 200 <= response.status < 300:
                raise RuntimeError(f"Wake API returned HTTP {response.status}")
            return json.loads(body) if body else {"status": "sent"}
    except error.HTTPError as exc:
        raise RuntimeError(f"Wake API returned HTTP {exc.code}: {exc.reason}") from exc
    except error.URLError as exc:
        raise RuntimeError(f"Wake API is unavailable: {exc.reason}") from exc
    except TimeoutError as exc:
        raise RuntimeError("Wake API timed out") from exc
    except OSError as exc:
        raise RuntimeError(f"Wake API connection failed: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise RuntimeError("Wake API returned invalid JSON") from exc


def check_3050_status() -> tuple[bool, str | None]:
    req = request.Request(
        url=SERVER_3050_STATUS_URL,
        method="GET",
        headers={"Cache-Control": "no-cache"},
    )
    try:
        with request.urlopen(req, timeout=3) as response:
            if response.status != 200:
                return False, f"HTTP {response.status}"
            body = response.read().decode("utf-8", errors="replace")
            if not body:
                return True, None
            data = json.loads(body)
            return True, str(data.get("computer") or "online")
    except (
        error.URLError,
        error.HTTPError,
        TimeoutError,
        ConnectionError,
        OSError,
        json.JSONDecodeError,
    ) as exc:
        return False, str(exc)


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
        root = self._get_xml(b"get jobhlist\r\n")
        states: list[int] = []
        for job in root:
            if len(job) < 2 or job[1].text is None:
                raise ValueError("Backburner job entry has no state")
            states.append(int(job[1].text))
        return states

    def get_server_states(self) -> dict[str, int]:
        root = self._get_xml(b"get srvlist\r\n")
        states: dict[str, int] = {}
        for server in root:
            if len(server) < 3 or server[1].text is None or server[2].text is None:
                raise ValueError("Backburner server entry has no state or name")
            states[str(server[2].text).casefold()] = int(server[1].text)
        return states

    def _get_xml(self, command: bytes) -> ET.Element:
        if self.session is None:
            raise ConnectionError("Backburner connection is not open")

        self.session.sendall(command)
        first_response = self._recv_until(b"\r\n")
        parts = first_response.decode("utf-8", errors="replace").split()
        if len(parts) < 2:
            raise ValueError(f"Invalid Backburner response: {first_response!r}")
        if int(parts[0]) != 251:
            raise ConnectionError(
                f"Backburner command failed: {first_response.decode('utf-8', errors='replace').strip()}"
            )

        payload_size = int(parts[1])
        payload = self._recv_exact(payload_size)

        xml_text = payload.decode("utf-8", errors="strict").rstrip("\x00\r\n")
        return ET.fromstring(xml_text)


def fetch_job_counts() -> dict[str, int]:
    with BackburnerJobStateClient(MANAGER_IP, MANAGER_PORT) as client:
        job_states = client.get_job_states()

    counts = {
        "completed": 0,
        "not_started": 0,
        "active": 0,
        "suspended": 0,
        "unknown": 0,
    }
    state_keys = {
        JOB_COMPLETED: "completed",
        JOB_NOT_STARTED: "not_started",
        JOB_ACTIVE: "active",
        JOB_SUSPENDED: "suspended",
    }
    for state in job_states:
        counts[state_keys.get(state, "unknown")] += 1
    counts["actionable"] = counts["not_started"] + counts["active"]
    counts["total"] = len(job_states)
    return counts


def fetch_backburner_server_states() -> dict[str, int]:
    with BackburnerJobStateClient(MANAGER_IP, MANAGER_PORT) as client:
        return client.get_server_states()


def send_shutdown_request(name: str, ip_address: str) -> bool:
    if ip_address in AUTO_SHUTDOWN_EXCLUDED_IPS:
        logger.error("Refusing shutdown request for excluded PC: %s (%s)", name, ip_address)
        return False
    req = request.Request(
        url=f"http://{ip_address}:{REMOTE_PC_API_PORT}/shutdown",
        data=b"{}",
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-Shutdown-Token": REMOTE_PC_API_TOKEN,
        },
    )
    try:
        with request.urlopen(req, timeout=3) as response:
            if not 200 <= response.status < 300:
                raise RuntimeError(f"HTTP {response.status}")
        logger.info("Shutdown request succeeded: %s (%s)", name, ip_address)
        return True
    except (error.URLError, error.HTTPError, TimeoutError, OSError) as exc:
        logger.warning("Shutdown request failed: %s (%s): %s", name, ip_address, exc)
        return False


def is_remote_pc_online(ip_address: str) -> bool:
    req = request.Request(
        url=f"http://{ip_address}:{REMOTE_PC_API_PORT}/status",
        method="GET",
        headers={"Cache-Control": "no-cache"},
    )
    try:
        with request.urlopen(req, timeout=2) as response:
            return 200 <= response.status < 300
    except (error.URLError, error.HTTPError, TimeoutError, OSError):
        return False


def shutdown_this_pc() -> None:
    logger.warning("All target render PCs are offline; shutting down Manager (%s)", MANAGER_IP)
    subprocess.Popen(
        ["shutdown.exe", "/s", "/t", "5", "/f"],
        creationflags=subprocess.CREATE_NO_WINDOW,
    )


class ManagerAutomation:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.thread: threading.Thread | None = None
        self.enabled = False
        self.empty_count = 0
        self.failure_count = 0
        self.shutdown_sent = False
        self.server_3050_online: bool | None = None
        self.server_3050_backburner_registered: bool | None = None
        self.server_3050_backburner_state: int | None = None
        self.server_3050_checked_at: str | None = None
        self.last_wake_requested_at: str | None = None
        self.last_wake_attempt_monotonic: float | None = None
        self.last_result: dict[str, object] = {
            "manager_available": False,
            "not_started": None,
            "active": None,
            "actionable": None,
            "completed": None,
            "suspended": None,
            "unknown": None,
            "total": None,
            "checked_at": None,
            "last_success_at": None,
            "error": "Not checked yet",
        }

    def start(self) -> None:
        with self.lock:
            if self.thread is not None and self.thread.is_alive():
                return
            self.stop_event.clear()
            self.thread = threading.Thread(
                target=self._run,
                name="backburner-poller",
                daemon=True,
            )
            self.thread.start()
        logger.info("Manager automation started; auto shutdown is OFF")

    def stop(self) -> None:
        self.stop_event.set()
        thread = self.thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=5)
        logger.info("Manager automation stopped")

    def set_enabled(self, enabled: bool) -> dict[str, object]:
        with self.lock:
            self.enabled = enabled
            self.empty_count = 0
            self.failure_count = 0
            self.shutdown_sent = False
        logger.info("Auto shutdown changed to %s; counters reset", "ON" if enabled else "OFF")
        return self.status()

    def status(self) -> dict[str, object]:
        with self.lock:
            cooldown_remaining = 0
            if self.last_wake_attempt_monotonic is not None:
                elapsed = time.monotonic() - self.last_wake_attempt_monotonic
                cooldown_remaining = max(
                    0,
                    int(SERVER_3050_WOL_COOLDOWN_SECONDS - elapsed),
                )
            return {
                "enabled": self.enabled,
                "empty_count": self.empty_count,
                "consecutive_failures": self.failure_count,
                "shutdown_sent": self.shutdown_sent,
                "poll_interval_seconds": POLL_INTERVAL_SECONDS,
                "required_consecutive_results": REQUIRED_CONSECUTIVE_RESULTS,
                "server_3050_online": self.server_3050_online,
                "server_3050_backburner_registered": self.server_3050_backburner_registered,
                "server_3050_backburner_state": self.server_3050_backburner_state,
                "server_3050_checked_at": self.server_3050_checked_at,
                "last_wake_requested_at": self.last_wake_requested_at,
                "wake_cooldown_seconds": SERVER_3050_WOL_COOLDOWN_SECONDS,
                "wake_cooldown_remaining_seconds": cooldown_remaining,
            }

    def jobs_status(self) -> dict[str, object]:
        with self.lock:
            result = dict(self.last_result)
            result["consecutive_failures"] = self.failure_count
            result["treated_as_empty"] = (
                self.failure_count >= REQUIRED_CONSECUTIVE_RESULTS
            )
            return result

    def combined_status(self) -> dict[str, object]:
        return {"jobs": self.jobs_status(), "auto_shutdown": self.status()}

    def poll_once(self) -> None:
        checked_at = utc_now_text()
        try:
            counts = fetch_job_counts()
        except (ConnectionError, OSError, AttributeError, IndexError, TypeError, ValueError) as exc:
            with self.lock:
                self.failure_count += 1
                self.empty_count = 0
                failure_count = self.failure_count
                enabled = self.enabled
                should_shutdown = (
                    enabled
                    and failure_count >= REQUIRED_CONSECUTIVE_RESULTS
                    and not self.shutdown_sent
                )
                self.last_result.update({
                    "manager_available": False,
                    "not_started": None,
                    "active": None,
                    "actionable": None,
                    "completed": None,
                    "suspended": None,
                    "unknown": None,
                    "total": None,
                    "checked_at": checked_at,
                    "error": str(exc),
                })
            logger.warning(
                "Manager poll failed (%d/%d): %s",
                failure_count,
                REQUIRED_CONSECUTIVE_RESULTS,
                exc,
            )
            if should_shutdown:
                self._shutdown_all("manager connection failed 3 times")
            return

        actionable = counts["actionable"]
        with self.lock:
            self.failure_count = 0
            enabled = self.enabled
            self.last_result.update({
                "manager_available": True,
                **counts,
                "checked_at": checked_at,
                "last_success_at": checked_at,
                "error": None,
            })
            if not enabled:
                self.empty_count = 0
                self.shutdown_sent = False
            elif actionable > 0:
                self.empty_count = 0
                self.shutdown_sent = False
            else:
                self.empty_count += 1
            empty_count = self.empty_count
            should_shutdown = (
                enabled
                and actionable == 0
                and empty_count >= REQUIRED_CONSECUTIVE_RESULTS
                and not self.shutdown_sent
            )

        logger.info(
            "Manager poll succeeded: not_started=%d active=%d actionable=%d enabled=%s empty=%d/%d",
            counts["not_started"],
            counts["active"],
            actionable,
            enabled,
            empty_count,
            REQUIRED_CONSECUTIVE_RESULTS,
        )
        if actionable > 0:
            self._ensure_3050_awake()
        elif should_shutdown:
            # Verify immediately before issuing the destructive requests.
            try:
                verification = fetch_job_counts()
            except (ConnectionError, OSError, AttributeError, IndexError, TypeError, ValueError) as exc:
                logger.warning("Final empty-queue verification failed; shutdown deferred: %s", exc)
                return
            if verification["actionable"] == 0:
                self._shutdown_all("queue was empty 3 times")
            else:
                with self.lock:
                    self.empty_count = 0
                    self.shutdown_sent = False
                logger.info("Shutdown cancelled: a job appeared during final verification")

    def _ensure_3050_awake(self) -> None:
        try:
            server_states = fetch_backburner_server_states()
            backburner_state = server_states.get(
                SERVER_3050_BACKBURNER_NAME.casefold()
            )
            # Backburner keeps powered-off servers in its list with state 0.
            # Any nonzero state means the server is currently registered/alive.
            registered = (
                backburner_state is not None
                and backburner_state != 0
            )
        except (ConnectionError, OSError, AttributeError, IndexError, TypeError, ValueError) as exc:
            registered = None
            backburner_state = None
            logger.warning("Could not check Backburner server list before WOL: %s", exc)

        with self.lock:
            self.server_3050_backburner_registered = registered
            self.server_3050_backburner_state = backburner_state

        if registered:
            logger.info(
                "%s is online in Backburner Manager (state=%d); WOL skipped",
                SERVER_3050_BACKBURNER_NAME,
                backburner_state,
            )
            return

        if backburner_state == 0:
            logger.info(
                "%s remains in Backburner list but is offline (state=0); checking HTTP status",
                SERVER_3050_BACKBURNER_NAME,
            )

        online, detail = check_3050_status()
        checked_at = utc_now_text()

        with self.lock:
            self.server_3050_online = online
            self.server_3050_checked_at = checked_at
            last_attempt = self.last_wake_attempt_monotonic

        if online:
            logger.info(
                "%s is already online via %s (%s); WOL skipped",
                SERVER_3050_NAME,
                SERVER_3050_STATUS_URL,
                detail or "status OK",
            )
            return

        now = time.monotonic()
        if last_attempt is not None:
            elapsed = now - last_attempt
            if elapsed < SERVER_3050_WOL_COOLDOWN_SECONDS:
                remaining = int(SERVER_3050_WOL_COOLDOWN_SECONDS - elapsed)
                logger.info(
                    "%s status unavailable (%s); WOL cooldown %d seconds remaining",
                    SERVER_3050_NAME,
                    detail or "no response",
                    remaining,
                )
                return

        # Record the attempt before the request so an unavailable relay is not
        # called every two minutes either.
        with self.lock:
            self.last_wake_attempt_monotonic = now
            self.last_wake_requested_at = checked_at

        try:
            request_3050_wake()
            logger.info(
                "WOL requested for %s via %s; status was unavailable (%s)",
                SERVER_3050_NAME,
                SERVER_3050_WAKE_API_URL,
                detail or "no response",
            )
        except RuntimeError as exc:
            logger.warning("WOL request failed for %s: %s", SERVER_3050_NAME, exc)

    def _shutdown_all(self, reason: str) -> None:
        with self.lock:
            if self.shutdown_sent or not self.enabled:
                return
            self.shutdown_sent = True
        logger.warning("Automatic shutdown started: %s", reason)
        remaining = list(RENDER_SERVERS)
        for attempt in range(1, REMOTE_SHUTDOWN_ATTEMPTS + 1):
            logger.warning(
                "Remote shutdown attempt %d/%d: %s",
                attempt,
                REMOTE_SHUTDOWN_ATTEMPTS,
                ", ".join(f"{name} ({ip})" for name, ip in remaining),
            )
            for name, ip_address in remaining:
                send_shutdown_request(name, ip_address)

            if self.stop_event.wait(REMOTE_SHUTDOWN_RETRY_INTERVAL_SECONDS):
                logger.warning("Shutdown verification interrupted; Manager will remain online")
                return
            remaining = [
                (name, ip_address)
                for name, ip_address in remaining
                if is_remote_pc_online(ip_address)
            ]
            if not remaining:
                shutdown_this_pc()
                return
            logger.info(
                "Render PCs still online after attempt %d/%d: %s",
                attempt,
                REMOTE_SHUTDOWN_ATTEMPTS,
                ", ".join(f"{name} ({ip})" for name, ip in remaining),
            )

        logger.error(
            "Render PCs remained online after 3 attempts; Manager will shut down anyway: %s",
            ", ".join(f"{name} ({ip})" for name, ip in remaining),
        )
        shutdown_this_pc()

    def _run(self) -> None:
        self.poll_once()
        while not self.stop_event.wait(POLL_INTERVAL_SECONDS):
            self.poll_once()


automation = ManagerAutomation()
atexit.register(automation.stop)


def is_shutdown_authorized() -> bool:
    if flask_request.remote_addr not in ALLOWED_IPS:
        return False
    supplied_token = flask_request.headers.get("X-Shutdown-Token", "")
    return secrets.compare_digest(supplied_token, API_TOKEN)


@app.after_request
def add_cors_headers(response):
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Headers"] = "X-Shutdown-Token, Content-Type"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    return response


@app.route("/status", methods=["GET"])
def server_status():
    return jsonify({
        "status": "online",
        "computer": subprocess.getoutput("hostname"),
        "manager_automation": automation.combined_status(),
    })


@app.route("/shutdown", methods=["POST", "OPTIONS"])
def shutdown_this_manager():
    if flask_request.method == "OPTIONS":
        return "", 204
    if not is_shutdown_authorized():
        return jsonify({"error": "unauthorized"}), 403

    logger.warning("Shutdown of this manager was requested by %s", flask_request.remote_addr)
    subprocess.Popen(
        ["shutdown.exe", "/s", "/t", "5", "/f"],
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    return jsonify({"result": "shutdown scheduled", "delay_seconds": 5})


@app.route("/api/v1/wake/3050-server", methods=["POST", "OPTIONS"])
def wake_3050_server():
    if flask_request.method == "OPTIONS":
        return "", 204
    result = request_3050_wake()
    logger.info("Manual WOL requested for %s via wake API", SERVER_3050_NAME)
    return jsonify(result)


@app.route("/api/v1/jobs/status", methods=["GET"])
def jobs_status():
    return jsonify(automation.jobs_status())


@app.route("/api/v1/auto-shutdown/status", methods=["GET"])
def auto_shutdown_status():
    return jsonify(automation.status())


@app.route("/api/v1/auto-shutdown/on", methods=["POST", "OPTIONS"])
def auto_shutdown_on():
    if flask_request.method == "OPTIONS":
        return "", 204
    return jsonify(automation.set_enabled(True))


@app.route("/api/v1/auto-shutdown/off", methods=["POST", "OPTIONS"])
def auto_shutdown_off():
    if flask_request.method == "OPTIONS":
        return "", 204
    return jsonify(automation.set_enabled(False))


@app.route("/api/v1/status", methods=["GET"])
def combined_status():
    return jsonify(automation.combined_status())


def main() -> None:
    automation.start()
    logger.info("Flask API starting on %s:%d", LISTEN_HOST, LISTEN_PORT)
    try:
        app.run(host=LISTEN_HOST, port=LISTEN_PORT, debug=False, threaded=True)
    finally:
        automation.stop()


if __name__ == "__main__":
    main()
