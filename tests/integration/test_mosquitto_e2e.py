import asyncio
import contextlib
import json
import os
import queue
import shutil
import socket
import ssl
import subprocess
import sys
import time
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import pytest
import pytest_asyncio
from aiohttp import web
from paho.mqtt.client import Client, MQTTv5
from paho.mqtt.enums import CallbackAPIVersion

from netgear_lte2mqtt import app as app_module
from netgear_lte2mqtt.app import HEARTBEAT_FILE, MonitorApp
from netgear_lte2mqtt.config import Config, get_config
from netgear_lte2mqtt.mqtt_client import MqttClient

pytestmark = pytest.mark.integration

COMPOSE_FILE: Final = Path(__file__).resolve().parent / "resources" / "docker-compose.yml"
DEFAULT_MOSQUITTO_IMAGE: Final = "docker.io/library/eclipse-mosquitto:2.1.4-alpine"
AUTH_USERNAME: Final = "testuser"
AUTH_PASSWORD: Final = "testpass"
MODEM_PASSWORD: Final = "modem-admin-secret"
LOCALHOST: Final = "127.0.0.1"
SUBPROCESS_TIMEOUT_SECONDS: Final = 30
COMPOSE_UP_TIMEOUT_SECONDS: Final = 120
READY_TIMEOUT_SECONDS: Final = 20.0
MESSAGE_TIMEOUT_SECONDS: Final = 10.0


@dataclass(frozen=True, slots=True)
class MosquittoEndpoints:
    """Connection parameters and Compose controls for the pinned Mosquitto test stack."""

    compose_cmd: tuple[str, ...]
    compose_env: dict[str, str]
    host: str
    plain_port: int
    auth_port: int
    tls_port: int
    restart_port: int
    ca_cert_path: Path
    username: str
    password: str

    def stop_restart_broker(self) -> None:
        """Stops the dedicated mosquitto-restart service."""
        _run_compose([*self.compose_cmd, "stop", "mosquitto-restart"], env=self.compose_env)

    def start_restart_broker(self) -> None:
        """Starts the dedicated mosquitto-restart service and waits until its port is open."""
        _run_compose([*self.compose_cmd, "start", "mosquitto-restart"], env=self.compose_env)
        _wait_for_port(self.host, self.restart_port)


@dataclass(frozen=True, slots=True)
class ReceivedMessage:
    """Snapshot of an MQTT v5 message received from Mosquitto."""

    topic: str
    payload: str
    retain: bool
    qos: int
    message_expiry_interval: int | None

    def json(self) -> dict[str, Any]:
        """Parses the message payload as a JSON dictionary."""
        return json.loads(self.payload)


class FakeNetgearModem:
    """In-process HTTP server emulating Netgear LTE modem /model.json and /Forms/config endpoints."""

    def __init__(
        self,
        *,
        model: str = "LM1200",
        serial_number: str = "SN0000000000",
        password: str = MODEM_PASSWORD,
        failover_enabled: bool = True,
    ) -> None:
        self.model = model
        self.serial_number = serial_number
        self.password = password
        self.failover_enabled = failover_enabled
        self.sec_token = "test-sec-token"
        self.active_cookie: str | None = None
        self.login_count = 0
        self.unreachable = False
        self.wire_connected = True
        self.mobile_connected = False
        self.upstream = "WAN"
        self.usage = 45219840
        self._runner: web.AppRunner | None = None
        self._port = 0

    @property
    def host(self) -> str:
        """Returns host:port string accepted by Config.MODEM_HOST and eternalegypt."""
        return f"{LOCALHOST}:{self._port}"

    def expire_session(self) -> None:
        """Invalidates the active modem session cookie so future polls see Guest role."""
        self.active_cookie = None

    async def start(self) -> None:
        """Starts the HTTP server on an ephemeral loopback port."""
        app = web.Application()
        app.router.add_get("/model.json", self._handle_model_json)
        app.router.add_post("/Forms/config", self._handle_login)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, LOCALHOST, 0)
        await site.start()
        sockets = site._server.sockets if site._server is not None else []  # pyright: ignore[reportAttributeAccessIssue]
        if not sockets:
            await runner.cleanup()
            raise RuntimeError("FakeNetgearModem failed to bind a local socket")
        self._port = int(sockets[0].getsockname()[1])
        self._runner = runner

    async def stop(self) -> None:
        """Stops the HTTP server cleanly."""
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    async def _handle_login(self, request: web.Request) -> web.Response:
        if self.unreachable:
            return web.Response(status=503, text="Modem offline")
        form = await request.post()
        if form.get("session.password") == self.password and form.get("token") == self.sec_token:
            self.login_count += 1
            self.active_cookie = f"sess-{self.login_count}"
            response = web.Response(status=200, text="OK")
            response.set_cookie("sessionId", self.active_cookie, path="/")
            return response
        return web.Response(status=401, text="Unauthorized")

    async def _handle_model_json(self, request: web.Request) -> web.Response:
        if self.unreachable:
            return web.Response(status=503, text="Modem offline")
        authenticated = self.active_cookie is not None and request.cookies.get("sessionId") == self.active_cookie
        payload: dict[str, Any] = {
            "session": {
                "secToken": self.sec_token,
                "userRole": "Admin" if authenticated else "Guest",
            },
            "general": {
                "model": self.model,
                "FSN": self.serial_number,
            },
            "wwan": {
                "connection": "Connected" if self.mobile_connected else "Disconnected",
                "connectionText": "4G",
                "connectionType": "IPv4",
                "currentNWserviceType": "LTE",
                "currentPSserviceType": "LTE",
                "registerNetworkDisplay": "Test Carrier",
                "roaming": False,
                "dataUsage": {"generic": {"dataTransferred": self.usage}},
            },
            "wwanadv": {
                "radioQuality": 85,
                "rxLevel": -92,
                "txLevel": -50,
                "curBand": "LTE B4",
                "cellId": 1234567,
            },
            "sms": {"msgs": []},
        }
        if self.failover_enabled and authenticated:
            payload["failover"] = {
                "backhaul": self.upstream,
                "wanConnected": self.wire_connected,
            }
        return web.json_response(payload)


class MqttRecorder:
    """Real Paho MQTT v5 subscriber that records delivered messages and properties."""

    def __init__(
        self,
        host: str,
        port: int,
        topic: str,
        *,
        username: str = "",
        password: str = "",
        ca_cert_path: Path | None = None,
    ) -> None:
        self._topic = topic
        self._messages: queue.Queue[ReceivedMessage] = queue.Queue()
        self._subscribed = asyncio.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._client = Client(
            client_id=f"test-sub-{uuid.uuid4().hex[:8]}",
            protocol=MQTTv5,
            callback_api_version=CallbackAPIVersion.VERSION2,
        )
        if username:
            self._client.username_pw_set(username, password or None)
        if ca_cert_path is not None:
            self._client.tls_set(
                ca_certs=str(ca_cert_path),
                cert_reqs=ssl.CERT_REQUIRED,
                tls_version=ssl.PROTOCOL_TLS_CLIENT,
            )
        self._client.on_connect = self._on_connect
        self._client.on_subscribe = self._on_subscribe
        self._client.on_message = self._on_message
        self._host = host
        self._port = port

    async def start(self) -> None:
        """Connects to Mosquitto and waits until the subscription is acknowledged."""
        self._loop = asyncio.get_running_loop()
        await asyncio.to_thread(self._client.connect, self._host, self._port, 30)
        self._client.loop_start()
        await asyncio.wait_for(self._subscribed.wait(), timeout=MESSAGE_TIMEOUT_SECONDS)

    def stop(self) -> None:
        """Disconnects cleanly and stops the background MQTT loop."""
        with contextlib.suppress(Exception):
            self._client.disconnect()
        self._client.loop_stop()

    async def wait_for(
        self,
        predicate: Callable[[ReceivedMessage], bool],
        *,
        timeout: float = MESSAGE_TIMEOUT_SECONDS,
    ) -> ReceivedMessage:
        """Waits for a received message matching predicate."""
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"Timed out waiting for matching MQTT message on topic '{self._topic}'")
            try:
                msg = await asyncio.to_thread(self._messages.get, True, min(remaining, 0.25))
            except queue.Empty:
                continue
            if predicate(msg):
                return msg

    def _on_connect(self, client: Client, _userdata: Any, _flags: Any, reason_code: Any, _props: Any = None) -> None:
        if reason_code == 0:
            client.subscribe(self._topic, qos=1)

    def _on_subscribe(self, _client: Client, _userdata: Any, _mid: int, _reason_codes: Any, _props: Any = None) -> None:
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self._subscribed.set)

    def _on_message(self, _client: Client, _userdata: Any, message: Any) -> None:
        props = getattr(message, "properties", None)
        expiry = getattr(props, "MessageExpiryInterval", None) if props is not None else None
        self._messages.put(
            ReceivedMessage(
                topic=str(message.topic),
                payload=message.payload.decode("utf-8"),
                retain=bool(message.retain),
                qos=int(message.qos),
                message_expiry_interval=int(expiry) if expiry is not None else None,
            )
        )


def _resolve_compose_prefix() -> tuple[str, ...]:
    """Resolves the Compose CLI prefix (Podman or Docker) for starting docker-compose.yml."""
    configured = os.environ.get("DOCKER", "").strip()
    candidates: list[str] = []
    if configured:
        resolved = shutil.which(configured) or (configured if Path(configured).is_file() else None)
        if resolved is not None:
            candidates.append(resolved)
    for binary in ("podman", "docker"):
        resolved = shutil.which(binary)
        if resolved is not None and resolved not in candidates:
            candidates.append(resolved)

    for runtime in candidates:
        probe = subprocess.run(
            [runtime, "compose", "version"],
            check=False,
            capture_output=True,
            timeout=SUBPROCESS_TIMEOUT_SECONDS,
        )
        if probe.returncode == 0:
            return (runtime, "compose")

    for standalone in ("podman-compose", "docker-compose"):
        resolved = shutil.which(standalone)
        if resolved is not None:
            return (resolved,)

    raise RuntimeError("No Compose CLI found (expected 'podman compose', 'docker compose', or standalone compose)")


def _resolve_mosquitto_image() -> str:
    """Resolves a fully-qualified pinned Mosquitto image reference for non-interactive pulls."""
    image = os.environ.get("MOSQUITTO_IMAGE", DEFAULT_MOSQUITTO_IMAGE).strip() or DEFAULT_MOSQUITTO_IMAGE
    if "/" not in image:
        return f"docker.io/library/{image}"
    return image


def _run_compose(
    cmd: list[str],
    *,
    env: dict[str, str],
    timeout: int = SUBPROCESS_TIMEOUT_SECONDS,
) -> subprocess.CompletedProcess[str]:
    """Runs a Compose command and surfaces stderr on failure."""
    try:
        return subprocess.run(cmd, env=env, check=True, capture_output=True, text=True, timeout=timeout)
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(f"Compose command failed (rc={exc.returncode}): {exc.stderr.strip()}") from exc


def _find_free_port() -> int:
    """Allocates an unused TCP port on localhost."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((LOCALHOST, 0))
        return int(sock.getsockname()[1])


def _wait_for_port(host: str, port: int, *, timeout: float = READY_TIMEOUT_SECONDS) -> None:
    """Blocks until a TCP listener accepts connections on host:port."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.5):
                return
        except OSError:
            time.sleep(0.1)
    raise TimeoutError(f"Timed out waiting for {host}:{port} to accept connections")


def _generate_tls_certs(cert_dir: Path) -> Path:
    """Generates a Python 3.14 strict-TLS-compatible ephemeral CA and localhost server certificate."""
    ca_key = cert_dir / "ca.key"
    ca_crt = cert_dir / "ca.crt"
    server_key = cert_dir / "server.key"
    server_csr = cert_dir / "server.csr"
    server_crt = cert_dir / "server.crt"
    server_ext = cert_dir / "server.ext"

    server_ext.write_text(
        "basicConstraints=CA:FALSE\n"
        "keyUsage=digitalSignature,keyEncipherment\n"
        "extendedKeyUsage=serverAuth\n"
        "subjectAltName=IP:127.0.0.1,DNS:localhost\n",
        encoding="utf-8",
    )

    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=Test MQTT CA",
            "-addext",
            "basicConstraints=critical,CA:TRUE",
            "-addext",
            "keyUsage=critical,keyCertSign,cRLSign",
            "-keyout",
            str(ca_key),
            "-out",
            str(ca_crt),
        ],
        check=True,
        capture_output=True,
        timeout=SUBPROCESS_TIMEOUT_SECONDS,
    )
    subprocess.run(
        [
            "openssl",
            "req",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-subj",
            "/CN=127.0.0.1",
            "-keyout",
            str(server_key),
            "-out",
            str(server_csr),
        ],
        check=True,
        capture_output=True,
        timeout=SUBPROCESS_TIMEOUT_SECONDS,
    )
    subprocess.run(
        [
            "openssl",
            "x509",
            "-req",
            "-in",
            str(server_csr),
            "-CA",
            str(ca_crt),
            "-CAkey",
            str(ca_key),
            "-CAcreateserial",
            "-out",
            str(server_crt),
            "-days",
            "1",
            "-extfile",
            str(server_ext),
        ],
        check=True,
        capture_output=True,
        timeout=SUBPROCESS_TIMEOUT_SECONDS,
    )

    # Ensure container uid 1883 (mosquitto) can read mounted ephemeral certs
    cert_dir.chmod(0o755)
    for cert_path in (ca_crt, server_crt, server_key):
        cert_path.chmod(0o644)
    return ca_crt


async def _fetch_retained(
    host: str,
    port: int,
    topic: str,
    *,
    wait_seconds: float = 0.8,
    username: str = "",
    password: str = "",
    ca_cert_path: Path | None = None,
) -> ReceivedMessage | None:
    """Connects a fresh MQTT v5 subscriber and returns any broker-retained message on topic."""
    recorder = MqttRecorder(
        host,
        port,
        topic,
        username=username,
        password=password,
        ca_cert_path=ca_cert_path,
    )
    await recorder.start()
    try:
        return await recorder.wait_for(lambda msg: msg.retain, timeout=wait_seconds)
    except TimeoutError:
        return None
    finally:
        recorder.stop()


def _make_config(
    *,
    modem_host: str,
    mqtt_host: str,
    mqtt_port: int,
    mqtt_topic: str,
    mqtt_client_id: str | None = None,
    mqtt_username: str = "",
    mqtt_password: str = "",
    mqtt_tls: bool = False,
    mqtt_validate_cert: bool = True,
    mqtt_ca_cert_path: str = "",
    mqtt_max_retries: int = 3,
    mqtt_publish_interval: int = 1,
) -> Config:
    """Constructs a validated Config for end-to-end integration tests."""
    return Config(
        MODEM_HOST=modem_host,
        MODEM_PASSWORD=MODEM_PASSWORD,
        MQTT_TOPIC=mqtt_topic,
        MQTT_HOST=mqtt_host,
        MQTT_PORT=mqtt_port,
        MQTT_CLIENT_ID=mqtt_client_id or f"e2e-{uuid.uuid4().hex[:8]}",
        MQTT_USERNAME=mqtt_username,
        MQTT_PASSWORD=mqtt_password,
        MQTT_TLS=mqtt_tls,
        MQTT_VALIDATE_CERT=mqtt_validate_cert,
        MQTT_CA_CERT_PATH=mqtt_ca_cert_path,
        MQTT_CONNECTION_TIMEOUT=10,
        MQTT_MAX_RETRIES=mqtt_max_retries,
        MQTT_PUBLISH_INTERVAL=mqtt_publish_interval,
        LOG_LEVEL="DEBUG",
    )


@pytest.fixture(scope="module")
def mosquitto_broker(tmp_path_factory: pytest.TempPathFactory) -> Iterator[MosquittoEndpoints]:
    """Starts the integration docker-compose.yml stack with static Mosquitto fixtures."""
    compose_prefix = _resolve_compose_prefix()
    project_name = f"netgear-lte2mqtt-e2e-{uuid.uuid4().hex[:8]}"
    compose_cmd = (*compose_prefix, "-p", project_name, "-f", str(COMPOSE_FILE))

    cert_dir = tmp_path_factory.mktemp("mosquitto-certs")
    ca_crt = _generate_tls_certs(cert_dir)

    plain_port = _find_free_port()
    auth_port = _find_free_port()
    tls_port = _find_free_port()
    restart_port = _find_free_port()

    compose_env = {
        **os.environ,
        "MOSQUITTO_IMAGE": _resolve_mosquitto_image(),
        "INTEGRATION_CERT_DIR": str(cert_dir),
        "MQTT_PLAIN_PORT": str(plain_port),
        "MQTT_AUTH_PORT": str(auth_port),
        "MQTT_TLS_PORT": str(tls_port),
        "MQTT_RESTART_PORT": str(restart_port),
    }

    _run_compose([*compose_cmd, "up", "-d"], env=compose_env, timeout=COMPOSE_UP_TIMEOUT_SECONDS)
    try:
        for port in (plain_port, auth_port, tls_port, restart_port):
            _wait_for_port(LOCALHOST, port)
        yield MosquittoEndpoints(
            compose_cmd=compose_cmd,
            compose_env=compose_env,
            host=LOCALHOST,
            plain_port=plain_port,
            auth_port=auth_port,
            tls_port=tls_port,
            restart_port=restart_port,
            ca_cert_path=ca_crt,
            username=AUTH_USERNAME,
            password=AUTH_PASSWORD,
        )
    finally:
        subprocess.run(
            [*compose_cmd, "down", "-v"],
            env=compose_env,
            check=False,
            capture_output=True,
            timeout=SUBPROCESS_TIMEOUT_SECONDS,
        )


@pytest_asyncio.fixture
async def fake_modem() -> AsyncIterator[FakeNetgearModem]:
    """Starts an in-process fake Netgear LM1200 modem HTTP server."""
    modem = FakeNetgearModem(model="LM1200", serial_number="SN0000000000", failover_enabled=True)
    await modem.start()
    try:
        yield modem
    finally:
        await modem.stop()


@pytest.fixture
def preserve_host_heartbeat() -> Iterator[None]:
    """Removes the host heartbeat file created by a SIGKILLed subprocess unless it existed beforehand."""
    # Subprocess imports netgear_lte2mqtt.app fresh and always writes the default HEARTBEAT_FILE path.
    heartbeat_existed = HEARTBEAT_FILE.exists()
    try:
        yield
    finally:
        if not heartbeat_existed:
            HEARTBEAT_FILE.unlink(missing_ok=True)


class TestMosquittoEndToEnd:
    @pytest.fixture(autouse=True)
    def isolate_heartbeat_file(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Isolates in-process MonitorApp readiness file operations to a per-test temporary path."""
        monkeypatch.setattr(app_module, "HEARTBEAT_FILE", tmp_path / "healthcheck")

    @pytest.mark.asyncio
    async def test_poll_session_recovery_outage_and_graceful_shutdown(
        self, mosquitto_broker: MosquittoEndpoints, fake_modem: FakeNetgearModem
    ) -> None:
        # Verify full MonitorApp lifecycle against real Mosquitto: publish, session re-login, outage, and shutdown
        topic = f"netgear-lte2mqtt/e2e-{uuid.uuid4().hex[:8]}/state"
        config = _make_config(
            modem_host=fake_modem.host,
            mqtt_host=mosquitto_broker.host,
            mqtt_port=mosquitto_broker.plain_port,
            mqtt_topic=topic,
            mqtt_publish_interval=1,
        )
        recorder = MqttRecorder(mosquitto_broker.host, mosquitto_broker.plain_port, topic)
        await recorder.start()

        app = MonitorApp(config)
        app_task = asyncio.create_task(app.run())
        try:
            # Initial telemetry arrives with MQTT v5 MessageExpiryInterval (3x interval)
            first_msg = await recorder.wait_for(lambda msg: msg.json().get("model") == "LM1200")
            first_payload = first_msg.json()
            assert first_payload["wire_connected"] is True
            assert first_payload["mobile_connected"] is False
            assert first_payload["upstream"] == "WAN"
            assert first_msg.message_expiry_interval == 3
            assert fake_modem.login_count == 1

            # Expire modem session cookie and switch to cellular failover; app must silently re-authenticate
            fake_modem.expire_session()
            fake_modem.wire_connected = False
            fake_modem.mobile_connected = True
            fake_modem.upstream = "LTE"
            recovered_msg = await recorder.wait_for(
                lambda msg: msg.json().get("wire_connected") is False and msg.json().get("mobile_connected") is True
            )
            assert recovered_msg.json()["upstream"] == "LTE"
            assert recovered_msg.message_expiry_interval == 3
            assert fake_modem.login_count == 2

            # Outage publishes retained '{}' without MessageExpiryInterval
            fake_modem.unreachable = True
            outage_msg = await recorder.wait_for(lambda msg: msg.json() == {})
            assert outage_msg.message_expiry_interval is None

            # Restore modem and verify telemetry resumes
            fake_modem.unreachable = False
            fake_modem.wire_connected = True
            fake_modem.mobile_connected = False
            fake_modem.upstream = "WAN"
            resumed_msg = await recorder.wait_for(lambda msg: msg.json().get("wire_connected") is True)
            assert resumed_msg.message_expiry_interval == 3

            # Graceful shutdown synchronously publishes non-expiring retained '{}'
            app.stop()
            await asyncio.wait_for(app_task, timeout=MESSAGE_TIMEOUT_SECONDS)
            shutdown_msg = await recorder.wait_for(lambda msg: msg.json() == {})
            assert shutdown_msg.message_expiry_interval is None

            retained = await _fetch_retained(mosquitto_broker.host, mosquitto_broker.plain_port, topic)
            assert retained is not None
            assert retained.json() == {}
            assert retained.message_expiry_interval is None
        finally:
            if not app_task.done():
                app.stop()
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(app_task, timeout=5.0)
            recorder.stop()

    @pytest.mark.asyncio
    async def test_non_failover_modem_and_dynamic_topic_resolution(self, mosquitto_broker: MosquittoEndpoints) -> None:
        # Regression: Verify non-failover modem (no failover block, wire_connected=None) publishes via dynamic topic
        modem = FakeNetgearModem(model="LB1120", serial_number="SN0000000001", failover_enabled=False)
        modem.mobile_connected = True
        await modem.start()

        prefix = f"netgear-lte2mqtt/e2e-{uuid.uuid4().hex[:8]}"
        resolved_topic = f"{prefix}/LB1120/SN0000000001/state"
        config = _make_config(
            modem_host=modem.host,
            mqtt_host=mosquitto_broker.host,
            mqtt_port=mosquitto_broker.plain_port,
            mqtt_topic=f"{prefix}/{{model}}/{{serial_number}}/state",
            mqtt_publish_interval=5,
        )
        recorder = MqttRecorder(mosquitto_broker.host, mosquitto_broker.plain_port, resolved_topic)
        await recorder.start()

        app = MonitorApp(config)
        app_task = asyncio.create_task(app.run())
        try:
            msg = await recorder.wait_for(lambda m: m.json().get("model") == "LB1120")
            payload = msg.json()
            assert payload["serial_number"] == "SN0000000001"
            assert payload["wire_connected"] is None
            assert payload["mobile_connected"] is True
            assert modem.login_count == 1
        finally:
            app.stop()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(app_task, timeout=5.0)
            recorder.stop()
            await modem.stop()

    @pytest.mark.asyncio
    async def test_live_telemetry_expires_while_empty_status_persists(
        self, mosquitto_broker: MosquittoEndpoints
    ) -> None:
        # Regression: Verify Mosquitto expires stale live telemetry after 3x interval while '{}' persists indefinitely
        live_topic = f"netgear-lte2mqtt/e2e-expiry-live-{uuid.uuid4().hex[:8]}/state"
        empty_topic = f"netgear-lte2mqtt/e2e-expiry-empty-{uuid.uuid4().hex[:8]}/state"

        live_client = MqttClient(
            _make_config(
                modem_host="127.0.0.1",
                mqtt_host=mosquitto_broker.host,
                mqtt_port=mosquitto_broker.plain_port,
                mqtt_topic=live_topic,
                mqtt_publish_interval=1,
            )
        )
        empty_client = MqttClient(
            _make_config(
                modem_host="127.0.0.1",
                mqtt_host=mosquitto_broker.host,
                mqtt_port=mosquitto_broker.plain_port,
                mqtt_topic=empty_topic,
                mqtt_publish_interval=1,
            )
        )
        await live_client.connect()
        await empty_client.connect()
        try:
            assert live_client.publish_status({"wire_connected": True}, wait=True) is True
            assert empty_client.publish_status({}, wait=True) is True

            # Wait past 3x publish interval (3s) so Mosquitto expires the retained live telemetry
            await asyncio.sleep(4.2)

            live_retained = await _fetch_retained(mosquitto_broker.host, mosquitto_broker.plain_port, live_topic)
            empty_retained = await _fetch_retained(mosquitto_broker.host, mosquitto_broker.plain_port, empty_topic)
            assert live_retained is None
            assert empty_retained is not None
            assert empty_retained.json() == {}
            assert empty_retained.message_expiry_interval is None
        finally:
            live_client.disconnect()
            empty_client.disconnect()

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("preserve_host_heartbeat")
    async def test_sigkill_delivers_retained_last_will_on_dynamic_topic(
        self, mosquitto_broker: MosquittoEndpoints, fake_modem: FakeNetgearModem
    ) -> None:
        # Verify abrupt SIGKILL of the real daemon triggers Mosquitto Last Will '{}' on the resolved dynamic topic
        prefix = f"netgear-lte2mqtt/e2e-lwt-{uuid.uuid4().hex[:8]}"
        resolved_topic = f"{prefix}/LM1200/SN0000000000/state"
        recorder = MqttRecorder(mosquitto_broker.host, mosquitto_broker.plain_port, resolved_topic)
        await recorder.start()

        env = {
            **os.environ,
            "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "src"),
            "MODEM_HOST": fake_modem.host,
            "MODEM_PASSWORD": MODEM_PASSWORD,
            "MQTT_HOST": mosquitto_broker.host,
            "MQTT_PORT": str(mosquitto_broker.plain_port),
            "MQTT_TOPIC": f"{prefix}/{{model}}/{{serial_number}}/state",
            "MQTT_CLIENT_ID": f"e2e-lwt-{uuid.uuid4().hex[:8]}",
            "MQTT_PUBLISH_INTERVAL": "1",
        }
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-u",
            "-m",
            "netgear_lte2mqtt.main",
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            # Wait until live telemetry is published by the real daemon process
            live_msg = await recorder.wait_for(lambda m: m.json().get("wire_connected") is True)
            assert live_msg.json()["model"] == "LM1200"

            # Kill abruptly without allowing graceful disconnect so Mosquitto fires Last Will
            proc.kill()
            await asyncio.wait_for(proc.wait(), timeout=5.0)

            lwt_msg = await recorder.wait_for(lambda m: m.json() == {})
            assert lwt_msg.message_expiry_interval is None

            retained = await _fetch_retained(mosquitto_broker.host, mosquitto_broker.plain_port, resolved_topic)
            assert retained is not None
            assert retained.json() == {}
            assert retained.message_expiry_interval is None
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
            recorder.stop()

    @pytest.mark.asyncio
    async def test_broker_restart_skips_offline_publishes_and_recovers(
        self, mosquitto_broker: MosquittoEndpoints
    ) -> None:
        # Verify MqttClient drops offline publishes during a Mosquitto restart and resumes after automatic reconnect
        topic = f"netgear-lte2mqtt/e2e-restart-{uuid.uuid4().hex[:8]}/state"
        client = MqttClient(
            _make_config(
                modem_host="127.0.0.1",
                mqtt_host=mosquitto_broker.host,
                mqtt_port=mosquitto_broker.restart_port,
                mqtt_topic=topic,
                mqtt_publish_interval=5,
            )
        )
        await client.connect()
        try:
            assert client.publish_status({"wire_connected": True, "cycle": 1}, wait=True) is True

            # Stop the dedicated broker service and wait for disconnect callback to mark session inactive
            mosquitto_broker.stop_restart_broker()
            deadline = time.monotonic() + MESSAGE_TIMEOUT_SECONDS
            while client._session_active and time.monotonic() < deadline:
                await asyncio.sleep(0.1)
            assert client._session_active is False
            assert client.publish_status({"wire_connected": True, "cycle": 2}) is False

            # Restart the service and wait for automatic Paho reconnect
            mosquitto_broker.start_restart_broker()
            deadline = time.monotonic() + MESSAGE_TIMEOUT_SECONDS
            while not client._session_active and time.monotonic() < deadline:
                await asyncio.sleep(0.1)
            assert client._session_active is True

            assert client.publish_status({"wire_connected": False, "cycle": 3}, wait=True) is True
            retained = await _fetch_retained(mosquitto_broker.host, mosquitto_broker.restart_port, topic)
            assert retained is not None
            assert retained.json() == {"wire_connected": False, "cycle": 3}
        finally:
            client.disconnect()

    # paho-mqtt 2.1.0 leaks ssl_sock inside _ssl_wrap_socket when do_handshake() raises SSLCertVerificationError
    @pytest.mark.filterwarnings("ignore:unclosed <ssl.SSLSocket:ResourceWarning")
    @pytest.mark.asyncio
    async def test_tls_validation_default_and_broker_auth_refusal(
        self, mosquitto_broker: MosquittoEndpoints, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Regression: Verify default TLS cert verification rejects untrusted certs, succeeds with CA or opt-out,
        # and refuses publishes after an auth-rejected CONNACK
        tls_topic = f"netgear-lte2mqtt/e2e-tls-{uuid.uuid4().hex[:8]}/state"

        # 1. Default MQTT_VALIDATE_CERT (true via get_config) rejects self-signed broker without custom CA
        for key in list(os.environ):
            if key.startswith(("MODEM_", "MQTT_", "LOG_LEVEL")):
                monkeypatch.delenv(key, raising=False)
        monkeypatch.setenv("MODEM_HOST", "127.0.0.1")
        monkeypatch.setenv("MODEM_PASSWORD", MODEM_PASSWORD)
        monkeypatch.setenv("MQTT_HOST", mosquitto_broker.host)
        monkeypatch.setenv("MQTT_PORT", str(mosquitto_broker.tls_port))
        monkeypatch.setenv("MQTT_TOPIC", tls_topic)
        monkeypatch.setenv("MQTT_TLS", "true")
        monkeypatch.setenv("MQTT_MAX_RETRIES", "1")
        default_tls_config = get_config()
        assert default_tls_config.MQTT_VALIDATE_CERT is True

        untrusted_client = MqttClient(default_tls_config)
        with pytest.raises(ssl.SSLCertVerificationError):
            await untrusted_client.connect()

        # 2. Providing MQTT_CA_CERT_PATH succeeds with default certificate validation enabled
        trusted_client = MqttClient(
            _make_config(
                modem_host="127.0.0.1",
                mqtt_host=mosquitto_broker.host,
                mqtt_port=mosquitto_broker.tls_port,
                mqtt_topic=tls_topic,
                mqtt_tls=True,
                mqtt_validate_cert=True,
                mqtt_ca_cert_path=str(mosquitto_broker.ca_cert_path),
            )
        )
        await trusted_client.connect()
        try:
            assert trusted_client.publish_status({"wire_connected": True, "tls": "verified"}, wait=True) is True
            retained = await _fetch_retained(
                mosquitto_broker.host,
                mosquitto_broker.tls_port,
                tls_topic,
                ca_cert_path=mosquitto_broker.ca_cert_path,
            )
            assert retained is not None
            assert retained.json() == {"wire_connected": True, "tls": "verified"}
        finally:
            trusted_client.disconnect()

        # 3. Explicit MQTT_VALIDATE_CERT=false connects to self-signed broker without custom CA
        insecure_client = MqttClient(
            _make_config(
                modem_host="127.0.0.1",
                mqtt_host=mosquitto_broker.host,
                mqtt_port=mosquitto_broker.tls_port,
                mqtt_topic=tls_topic,
                mqtt_tls=True,
                mqtt_validate_cert=False,
            )
        )
        await insecure_client.connect()
        try:
            assert insecure_client.publish_status({"wire_connected": True, "tls": "insecure"}, wait=True) is True
        finally:
            insecure_client.disconnect()

        # 4. Bad credentials on authenticated listener fail connect() with ConnectionError and reject publishes
        auth_topic = f"netgear-lte2mqtt/e2e-auth-{uuid.uuid4().hex[:8]}/state"
        bad_auth_client = MqttClient(
            _make_config(
                modem_host="127.0.0.1",
                mqtt_host=mosquitto_broker.host,
                mqtt_port=mosquitto_broker.auth_port,
                mqtt_topic=auth_topic,
                mqtt_username="wronguser",
                mqtt_password="wrongpassword",
                mqtt_max_retries=1,
            )
        )
        try:
            with pytest.raises(ConnectionError):
                await bad_auth_client.connect()
            assert bad_auth_client._session_active is False
            assert bad_auth_client.publish_status({"wire_connected": True}) is False
        finally:
            bad_auth_client.disconnect()

        # 5. Valid credentials on authenticated listener succeed
        good_auth_client = MqttClient(
            _make_config(
                modem_host="127.0.0.1",
                mqtt_host=mosquitto_broker.host,
                mqtt_port=mosquitto_broker.auth_port,
                mqtt_topic=auth_topic,
                mqtt_username=mosquitto_broker.username,
                mqtt_password=mosquitto_broker.password,
            )
        )
        await good_auth_client.connect()
        try:
            assert good_auth_client.publish_status({"wire_connected": True, "auth": "ok"}, wait=True) is True
            retained_auth = await _fetch_retained(
                mosquitto_broker.host,
                mosquitto_broker.auth_port,
                auth_topic,
                username=mosquitto_broker.username,
                password=mosquitto_broker.password,
            )
            assert retained_auth is not None
            assert retained_auth.json() == {"wire_connected": True, "auth": "ok"}
        finally:
            good_auth_client.disconnect()
