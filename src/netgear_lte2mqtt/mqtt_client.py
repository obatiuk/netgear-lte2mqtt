import asyncio
import contextlib
import json
import logging
import ssl
from collections.abc import Mapping
from typing import Any, Final

from paho.mqtt.client import Client, MQTTv5
from paho.mqtt.enums import CallbackAPIVersion, MQTTErrorCode
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.properties import Properties

from netgear_lte2mqtt.config import Config

logger = logging.getLogger(__name__)

MQTT_QOS: Final = 1
MQTT_SUCCESS_RC: Final = 0
MQTT_KEEPALIVE_SECONDS: Final = 60
MIN_RECONNECT_DELAY: Final = 1
BACKOFF_BASE: Final = 2
MAX_BACKOFF_SECONDS: Final = 60
PUBLISH_TIMEOUT_SECONDS: Final = 5.0
EXPIRY_INTERVAL_MULTIPLIER: Final = 3
UNLIMITED_RETRIES_LABEL: Final = "unlimited"
EMPTY_STATUS_PAYLOAD: Final = json.dumps({})


class MqttClient:
    """Client for managing MQTT connectivity and publishing."""

    __slots__ = (
        "_client",
        "_config",
        "_connack_event",
        "_connack_reason_code",
        "_connected",
        "_loop",
        "_publish_properties",
        "_session_active",
        "_topic",
    )

    def __init__(self, config: Config) -> None:
        """Initializes the MQTT v5 client, properties, Last Will, authentication, and TLS."""
        self._config = config
        self._topic = config.MQTT_TOPIC
        self._connected = False
        self._session_active = True
        self._connack_event: asyncio.Event | None = None
        self._connack_reason_code: Any = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._publish_properties = Properties(PacketTypes.PUBLISH)
        self._publish_properties.MessageExpiryInterval = config.MQTT_PUBLISH_INTERVAL * EXPIRY_INTERVAL_MULTIPLIER

        self._client = Client(
            client_id=config.MQTT_CLIENT_ID,
            protocol=MQTTv5,
            callback_api_version=CallbackAPIVersion.VERSION2,
        )
        self._client.connect_timeout = float(config.MQTT_CONNECTION_TIMEOUT)
        self._client.on_pre_connect = self._on_pre_connect
        self._client.on_connect = self._on_connect
        self._client.on_disconnect = self._on_disconnect
        self._client.reconnect_delay_set(min_delay=MIN_RECONNECT_DELAY, max_delay=MAX_BACKOFF_SECONDS)
        self._setup_auth()
        self.set_topic(self._topic)
        self._setup_tls()
        self._client.enable_logger()

    @property
    def topic(self) -> str:
        """Returns the active MQTT topic."""
        return self._topic

    def set_topic(self, topic: str) -> None:
        """Updates the active MQTT topic and configures the Last Will message."""
        self._topic = topic
        self._client.will_set(
            self._topic,
            payload=EMPTY_STATUS_PAYLOAD,
            qos=MQTT_QOS,
            retain=True,
        )
        logger.debug("Configured MQTT Last Will on topic '%s' with payload '%s'", self._topic, EMPTY_STATUS_PAYLOAD)

    async def connect(self, stop_event: asyncio.Event | None = None) -> None:
        """Establishes connection to the MQTT broker with exponential backoff retry logic."""
        connect_attempts = 0
        while self._config.MQTT_MAX_RETRIES <= 0 or connect_attempts < self._config.MQTT_MAX_RETRIES:
            if stop_event is not None and stop_event.is_set():
                self._session_active = False
                return

            try:
                await self._connect_once(stop_event)
                return
            except Exception as e:
                if stop_event is not None and stop_event.is_set():
                    return

                connect_attempts += 1
                if 0 < self._config.MQTT_MAX_RETRIES <= connect_attempts:
                    logger.error("Failed to connect to MQTT broker after %d attempts", connect_attempts)
                    raise

                max_retries_label = (
                    str(self._config.MQTT_MAX_RETRIES) if self._config.MQTT_MAX_RETRIES > 0 else UNLIMITED_RETRIES_LABEL
                )
                wait_time = min(BACKOFF_BASE ** (connect_attempts - 1), MAX_BACKOFF_SECONDS)
                logger.warning(
                    "MQTT connection attempt %d/%s failed: %s. Retrying in %ds...",
                    connect_attempts,
                    max_retries_label,
                    e,
                    wait_time,
                )
                if stop_event is not None:
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(stop_event.wait(), timeout=wait_time)
                    if stop_event.is_set():
                        return
                else:
                    await asyncio.sleep(wait_time)

    def publish_status(self, status: Mapping[str, Any], *, wait: bool = False) -> bool:
        """Publishes the modem status dictionary as JSON to the configured MQTT topic."""
        if not self._session_active:
            logger.error("Failed to publish status to topic '%s': MQTT session is not active", self._topic)
            return False

        serializable = status if isinstance(status, dict) else dict(status)
        is_empty = not serializable
        payload = EMPTY_STATUS_PAYLOAD if is_empty else json.dumps(serializable)
        properties = None if is_empty else self._publish_properties

        try:
            result = self._client.publish(
                self._topic,
                payload,
                qos=MQTT_QOS,
                retain=True,
                properties=properties,
            )
            if result[0] == MQTT_SUCCESS_RC:
                if wait and hasattr(result, "wait_for_publish"):
                    result.wait_for_publish(timeout=PUBLISH_TIMEOUT_SECONDS)
                    if hasattr(result, "is_published") and not result.is_published():
                        logger.error(
                            "Timed out waiting for publish acknowledgement on topic '%s' after %.1fs",
                            self._topic,
                            PUBLISH_TIMEOUT_SECONDS,
                        )
                        return False
                expiry_label = (
                    "none" if is_empty else f"{self._config.MQTT_PUBLISH_INTERVAL * EXPIRY_INTERVAL_MULTIPLIER}s"
                )
                logger.debug(
                    "Published status to topic '%s' (qos=%d, retain=True, expiry=%s): %s",
                    self._topic,
                    MQTT_QOS,
                    expiry_label,
                    payload,
                )
                return True

            logger.error("Failed to publish status to topic '%s' (rc=%s)", self._topic, result[0])
            return False
        except Exception as e:  # noqa: BLE001
            logger.error("Exception while publishing status to topic '%s': %s", self._topic, e)
            return False

    def disconnect(self) -> None:
        """Publishes empty status, disconnects from the broker, and stops the MQTT loop."""
        if not self._connected:
            return
        logger.debug("Publishing empty status payload before disconnecting from MQTT broker...")
        self.publish_status({}, wait=True)
        self._client.disconnect()
        self._client.loop_stop()
        # Paho's loop_stop() joins the network thread without closing its wake-up socketpair.
        self._client._reset_sockets()
        self._connected = False
        self._session_active = False
        logger.info("Disconnected from MQTT broker")

    async def _connect_once(self, stop_event: asyncio.Event | None) -> None:
        """Executes a single socket connect and MQTT CONNACK handshake attempt."""
        connack_event = asyncio.Event()
        self._connack_event = connack_event
        self._loop = asyncio.get_running_loop()
        self._connack_reason_code = None
        self._session_active = False

        socket_opened = False
        loop_started = False
        try:
            logger.debug(
                "Connecting to MQTT broker at %s:%d (client_id=%s)...",
                self._config.MQTT_HOST,
                self._config.MQTT_PORT,
                self._config.MQTT_CLIENT_ID,
            )
            await asyncio.to_thread(
                self._client.connect,
                self._config.MQTT_HOST,
                self._config.MQTT_PORT,
                MQTT_KEEPALIVE_SECONDS,
                clean_start=True,
            )
            socket_opened = True

            if stop_event is not None and stop_event.is_set():
                self._abort_attempt(loop_started=False)
                return

            self._client.loop_start()
            loop_started = True

            if not await self._wait_for_connack(connack_event, stop_event):
                self._abort_attempt(loop_started=True)
                return

            if self._connack_reason_code != MQTT_SUCCESS_RC:
                if self._connack_reason_code is None:
                    raise ConnectionError("MQTT broker disconnected before sending CONNACK")
                raise ConnectionError(f"MQTT broker refused connection (reason_code={self._connack_reason_code})")

            self._connected = True
            logger.info("Connected to MQTT broker at %s:%d", self._config.MQTT_HOST, self._config.MQTT_PORT)
        except BaseException:
            if socket_opened or loop_started:
                self._abort_attempt(loop_started=loop_started)
            else:
                self._connected = False
                self._session_active = False
            raise
        finally:
            self._connack_event = None

    async def _wait_for_connack(self, connack_event: asyncio.Event, stop_event: asyncio.Event | None) -> bool:
        """Waits for CONNACK or pre-CONNACK disconnect, raced with stop_event and MQTT_CONNECTION_TIMEOUT."""
        timeout = self._config.MQTT_CONNECTION_TIMEOUT
        if stop_event is None:
            try:
                await asyncio.wait_for(connack_event.wait(), timeout=timeout)
            except TimeoutError:
                raise TimeoutError(f"Timed out waiting for MQTT CONNACK after {timeout}s") from None
            return True

        connack_task = asyncio.create_task(connack_event.wait())
        stop_task = asyncio.create_task(stop_event.wait())
        try:
            done, _ = await asyncio.wait(
                (connack_task, stop_task),
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            for task in (connack_task, stop_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(connack_task, stop_task, return_exceptions=True)

        if not done:
            raise TimeoutError(f"Timed out waiting for MQTT CONNACK after {timeout}s")
        return not stop_event.is_set()

    def _abort_attempt(self, *, loop_started: bool) -> None:
        """Disconnects and optionally stops the network loop for a failed or cancelled connect attempt."""
        try:
            with contextlib.suppress(Exception):
                self._client.disconnect()
        finally:
            if loop_started:
                self._client.loop_stop()
            # Paho's loop_stop() leaves _sockpairR/_sockpairW open; reset stopped client sockets before retry.
            self._client._reset_sockets()
            self._connected = False
            self._session_active = False

    def _signal_connack(self) -> None:
        """Signals any pending connect() waiter on the owning asyncio event loop."""
        loop = self._loop
        event = self._connack_event
        if loop is not None and event is not None and not loop.is_closed():
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(event.set)

    def _setup_auth(self) -> None:
        """Configures username and password authentication if provided."""
        if self._config.MQTT_USERNAME:
            self._client.username_pw_set(self._config.MQTT_USERNAME, self._config.MQTT_PASSWORD or None)
            logger.debug("Configured MQTT authentication for user '%s'", self._config.MQTT_USERNAME)

    def _setup_tls(self) -> None:
        """Configures TLS settings for the MQTT client."""
        if self._config.MQTT_TLS:
            ca_certs = self._config.MQTT_CA_CERT_PATH or None
            cert_reqs = ssl.CERT_REQUIRED if self._config.MQTT_VALIDATE_CERT else ssl.CERT_NONE
            self._client.tls_set(
                ca_certs=ca_certs,
                cert_reqs=cert_reqs,
                tls_version=ssl.PROTOCOL_TLS_CLIENT,
            )
            self._client.tls_insecure_set(not self._config.MQTT_VALIDATE_CERT)
            logger.debug(
                "Configured MQTT TLS (validate_cert=%s, ca_certs=%s)",
                self._config.MQTT_VALIDATE_CERT,
                ca_certs or "system-default",
            )

    def _on_pre_connect(self, client: Any, _userdata: Any) -> None:
        """Clears queued unacknowledged QoS 1 messages before Paho reconnects to prevent stale replay."""
        out_mutex = getattr(client, "_out_message_mutex", None)
        out_messages = getattr(client, "_out_messages", None)
        if out_mutex is None or not isinstance(out_messages, dict):
            return

        with out_mutex:
            discarded = list(out_messages.values())
            out_messages.clear()
            client._inflight_messages = 0

        for msg in discarded:
            info = getattr(msg, "info", None)
            if info is not None:
                info.rc = MQTTErrorCode.MQTT_ERR_CONN_LOST
                info._set_as_published()

        if discarded:
            logger.debug("Cleared %d queued unacknowledged MQTT message(s) before reconnect", len(discarded))

    def _on_connect(self, _client: Any, _userdata: Any, _flags: Any, reason_code: Any, _properties: Any = None) -> None:
        """Callback invoked when the client connects or reconnects to the MQTT broker."""
        self._connack_reason_code = reason_code
        if reason_code == MQTT_SUCCESS_RC:
            self._session_active = True
            logger.info("MQTT session active with broker at %s:%d", self._config.MQTT_HOST, self._config.MQTT_PORT)
        else:
            self._session_active = False
            logger.error("MQTT broker connection refused (reason_code=%s)", reason_code)
        self._signal_connack()

    def _on_disconnect(
        self, _client: Any, _userdata: Any, _flags: Any, reason_code: Any, _properties: Any = None
    ) -> None:
        """Callback invoked when the client disconnects from the MQTT broker."""
        self._session_active = False
        if reason_code == MQTT_SUCCESS_RC:
            logger.debug("MQTT client disconnected cleanly")
        else:
            logger.warning(
                "Unexpected disconnect from MQTT broker (reason_code=%s); "
                "background loop will attempt to reconnect automatically",
                reason_code,
            )
        self._signal_connack()
