import asyncio
import contextlib
import gc
import json
import logging
import ssl
from dataclasses import replace
from types import MappingProxyType
from typing import Literal
from unittest.mock import MagicMock, patch

import pytest
from paho.mqtt.enums import MQTTErrorCode

from netgear_lte2mqtt.config import Config
from netgear_lte2mqtt.mqtt_client import (
    EXPIRY_INTERVAL_MULTIPLIER,
    MQTT_KEEPALIVE_SECONDS,
    PUBLISH_TIMEOUT_SECONDS,
    MqttClient,
)


class TestMqttClient:
    @pytest.mark.asyncio
    @patch("netgear_lte2mqtt.mqtt_client.Client")
    async def test_connect_success(self, mock_client_cls: MagicMock, mock_config: Config) -> None:
        # Regression: Verify socket connect_timeout is set from MQTT_CONNECTION_TIMEOUT while
        # connect() receives MQTT_KEEPALIVE_SECONDS as keepalive via asyncio.to_thread
        mock_client = mock_client_cls.return_value
        custom_config = replace(mock_config, MQTT_CONNECTION_TIMEOUT=15)
        client = MqttClient(custom_config)
        _mock_connack_on_loop_start(mock_client, client)

        assert client.topic == custom_config.MQTT_TOPIC
        assert mock_client.connect_timeout == 15.0
        await client.connect()

        mock_client.will_set.assert_called_once_with(
            custom_config.MQTT_TOPIC, payload=json.dumps({}), qos=1, retain=True
        )
        mock_client.connect.assert_called_once_with(
            custom_config.MQTT_HOST, custom_config.MQTT_PORT, MQTT_KEEPALIVE_SECONDS, clean_start=True
        )
        mock_client.loop_start.assert_called_once()
        assert client._connected is True
        assert client._session_active is True

    @patch("netgear_lte2mqtt.mqtt_client.Client")
    def test_auth_configured_when_username_present(self, mock_client_cls: MagicMock, mock_config: Config) -> None:
        # Verify broker username and password credentials are set when configured
        mock_client = mock_client_cls.return_value
        auth_config = replace(mock_config, MQTT_USERNAME="broker_user", MQTT_PASSWORD="broker_password")

        MqttClient(auth_config)

        mock_client.username_pw_set.assert_called_once_with("broker_user", "broker_password")

    @pytest.mark.asyncio
    @patch("netgear_lte2mqtt.mqtt_client.Client")
    async def test_connect_retry_then_success(self, mock_client_cls: MagicMock, mock_config: Config) -> None:
        # Verify transient broker connection failures retry with backoff and succeed
        mock_client = mock_client_cls.return_value
        # Fail twice, then succeed
        mock_client.connect.side_effect = [Exception("Fail"), Exception("Fail"), None]
        client = MqttClient(mock_config)
        _mock_connack_on_loop_start(mock_client, client)

        with patch("asyncio.sleep", return_value=None):  # Don't actually sleep in tests
            await client.connect()

        assert mock_client.connect.call_count == 3

    @pytest.mark.asyncio
    @patch("netgear_lte2mqtt.mqtt_client.Client")
    async def test_connect_max_retries_exceeded(self, mock_client_cls: MagicMock, mock_config: Config) -> None:
        # Verify connection failure raises after exhausting configured retries
        mock_client = mock_client_cls.return_value
        mock_client.connect.side_effect = RuntimeError("Permanent Fail")
        client = MqttClient(mock_config)

        with patch("asyncio.sleep", return_value=None), pytest.raises(RuntimeError, match="Permanent Fail"):
            await client.connect()

        assert mock_client.connect.call_count == 3

    @patch("netgear_lte2mqtt.mqtt_client.Client")
    def test_publish_status_success(self, mock_client_cls: MagicMock, mock_config: Config) -> None:
        # Verify JSON payload, QoS 1, retain flag, and MQTT v5 MessageExpiryInterval property
        mock_client = mock_client_cls.return_value
        mock_client.publish.return_value = (0, None)  # Return code 0 for success
        client = MqttClient(mock_config)
        status = {"wire_connected": True, "upstream": "Wired"}

        published = client.publish_status(status)

        assert published is True
        mock_client.publish.assert_called_once()
        call_args, call_kwargs = mock_client.publish.call_args
        assert call_args == (mock_config.MQTT_TOPIC, json.dumps(status))
        assert call_kwargs["qos"] == 1
        assert call_kwargs["retain"] is True
        assert (
            call_kwargs["properties"].MessageExpiryInterval
            == mock_config.MQTT_PUBLISH_INTERVAL * EXPIRY_INTERVAL_MULTIPLIER
        )

    @patch("netgear_lte2mqtt.mqtt_client.Client")
    def test_publish_empty_status_omits_message_expiry(self, mock_client_cls: MagicMock, mock_config: Config) -> None:
        # Regression: Verify empty status '{}' publishes omit MessageExpiryInterval to match non-expiring Last Will
        mock_client = mock_client_cls.return_value
        mock_client.publish.return_value = (0, None)
        client = MqttClient(mock_config)

        published = client.publish_status({})

        assert published is True
        call_args, call_kwargs = mock_client.publish.call_args
        assert call_args == (mock_config.MQTT_TOPIC, json.dumps({}))
        assert call_kwargs["qos"] == 1
        assert call_kwargs["retain"] is True
        assert call_kwargs["properties"] is None

    @patch("netgear_lte2mqtt.mqtt_client.Client")
    def test_publish_status_accepts_readonly_mapping(self, mock_client_cls: MagicMock, mock_config: Config) -> None:
        # Verify publish_status accepts any collections.abc.Mapping and serializes it to JSON
        mock_client = mock_client_cls.return_value
        mock_client.publish.return_value = (0, None)
        client = MqttClient(mock_config)
        readonly_status = MappingProxyType({"wire_connected": True, "upstream": "Wired"})

        published = client.publish_status(readonly_status)

        assert published is True
        call_args, _ = mock_client.publish.call_args
        assert call_args == (mock_config.MQTT_TOPIC, json.dumps({"wire_connected": True, "upstream": "Wired"}))

    @patch("netgear_lte2mqtt.mqtt_client.Client")
    def test_publish_status_fail(self, mock_client_cls: MagicMock, mock_config: Config) -> None:
        # Verify non-zero publish return code returns False without waiting for publish or raising
        # Simulate MQTT publish failure (return code != 0)
        mock_client = mock_client_cls.return_value
        mock_msg_info = MagicMock()
        mock_msg_info.__getitem__.side_effect = lambda idx: 1 if idx == 0 else "Failure"
        mock_client.publish.return_value = mock_msg_info
        client = MqttClient(mock_config)

        # Should return False and skip wait_for_publish when publishing fails
        published = client.publish_status({"wire_connected": True}, wait=True)
        assert published is False
        mock_msg_info.wait_for_publish.assert_not_called()

    @patch("netgear_lte2mqtt.mqtt_client.Client")
    def test_publish_exception_returns_false(self, mock_client_cls: MagicMock, mock_config: Config) -> None:
        # Verify exceptions raised by client.publish are caught and return False
        # Test that publishing doesn't crash if client raises an exception
        mock_client = mock_client_cls.return_value
        mock_client.publish.side_effect = RuntimeError("Socket closed")
        client = MqttClient(mock_config)

        published = client.publish_status({"wire_connected": False})
        assert published is False

    @pytest.mark.asyncio
    @patch("netgear_lte2mqtt.mqtt_client.Client")
    async def test_disconnect_waits_for_empty_publish_only_when_connected(
        self, mock_client_cls: MagicMock, mock_config: Config
    ) -> None:
        # Regression: Verify disconnect is a no-op before connect, waits for empty status publish,
        # and calls client.disconnect() before loop_stop() so the DISCONNECT packet is flushed
        mock_client = mock_client_cls.return_value
        mock_msg_info = MagicMock()
        mock_msg_info.__getitem__.side_effect = lambda idx: 0 if idx == 0 else None
        mock_client.publish.return_value = mock_msg_info
        client = MqttClient(mock_config)
        _mock_connack_on_loop_start(mock_client, client)

        # Calling disconnect before connect should be a no-op
        client.disconnect()
        mock_client.publish.assert_not_called()
        mock_client.disconnect.assert_not_called()

        await client.connect()
        client.disconnect()

        mock_msg_info.wait_for_publish.assert_called_once_with(timeout=PUBLISH_TIMEOUT_SECONDS)
        mock_client.disconnect.assert_called_once()
        mock_client.loop_stop.assert_called_once()
        call_names = [c[0] for c in mock_client.mock_calls]
        assert call_names.index("disconnect") < call_names.index("loop_stop")

    @patch("netgear_lte2mqtt.mqtt_client.Client")
    def test_callbacks_log_without_error(self, mock_client_cls: MagicMock, mock_config: Config) -> None:
        # Verify connect and disconnect callbacks handle both success and error reason codes
        client = MqttClient(mock_config)
        client._on_connect(None, None, None, 0)
        client._on_connect(None, None, None, 135)
        client._on_disconnect(None, None, None, 0)
        client._on_disconnect(None, None, None, 1)

    @pytest.mark.asyncio
    @patch("netgear_lte2mqtt.mqtt_client.Client")
    async def test_connect_aborts_when_stop_event_set_during_retry(
        self, mock_client_cls: MagicMock, mock_config: Config
    ) -> None:
        # Regression: Verify connect() aborts unlimited retries cleanly when stop_event is set
        mock_client = mock_client_cls.return_value
        unlimited_config = replace(mock_config, MQTT_MAX_RETRIES=0)
        client = MqttClient(unlimited_config)
        stop_event = asyncio.Event()

        def fail_and_stop(*_args: object, **_kwargs: object) -> None:
            stop_event.set()
            raise RuntimeError("Broker down")

        mock_client.connect.side_effect = fail_and_stop

        await client.connect(stop_event=stop_event)

        assert mock_client.connect.call_count == 1
        mock_client.loop_start.assert_not_called()

    @pytest.mark.asyncio
    @patch("netgear_lte2mqtt.mqtt_client.Client")
    async def test_unlimited_retries_logs_ascii_unlimited_label(
        self, mock_client_cls: MagicMock, mock_config: Config, caplog: pytest.LogCaptureFixture
    ) -> None:
        # Verify MQTT_MAX_RETRIES=0 logs plain-ASCII unlimited retry progress
        mock_client = mock_client_cls.return_value
        mock_client.connect.side_effect = [RuntimeError("Transient"), None]
        unlimited_config = replace(mock_config, MQTT_MAX_RETRIES=0)
        client = MqttClient(unlimited_config)
        _mock_connack_on_loop_start(mock_client, client)

        with (
            patch("asyncio.sleep", return_value=None),
            caplog.at_level(logging.WARNING, logger="netgear_lte2mqtt.mqtt_client"),
        ):
            await client.connect()

        warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert "attempt 1/unlimited failed" in warnings[0]

    @patch("netgear_lte2mqtt.mqtt_client.Client")
    def test_publish_skipped_when_session_inactive(self, mock_client_cls: MagicMock, mock_config: Config) -> None:
        # Regression: Verify publish_status does not queue QoS 1 messages while disconnected
        mock_client = mock_client_cls.return_value
        mock_client.publish.return_value = (0, None)
        client = MqttClient(mock_config)

        # Simulate unexpected broker disconnect
        client._on_disconnect(None, None, None, 1)
        assert client.publish_status({"wire_connected": True}) is False
        mock_client.publish.assert_not_called()

        # Simulate broker connection refused
        client._on_connect(None, None, None, 135)
        assert client.publish_status({"wire_connected": True}) is False
        mock_client.publish.assert_not_called()

        # Simulate broker reconnect success
        client._on_connect(None, None, None, 0)
        assert client.publish_status({"wire_connected": True}) is True
        mock_client.publish.assert_called_once()

    @pytest.mark.asyncio
    @patch("netgear_lte2mqtt.mqtt_client.Client")
    async def test_connect_connack_refusal_retries_and_raises(
        self, mock_client_cls: MagicMock, mock_config: Config
    ) -> None:
        # Regression: Verify CONNACK refusal (135) retries, cleans up loop per attempt, raises ConnectionError,
        # and leaves session inactive
        mock_client = mock_client_cls.return_value
        client = MqttClient(mock_config)
        _mock_connack_on_loop_start(mock_client, client, reason_code=135)

        with patch("asyncio.sleep", return_value=None), pytest.raises(ConnectionError, match="135"):
            await client.connect()

        assert mock_client.connect.call_count == mock_config.MQTT_MAX_RETRIES
        assert mock_client.loop_start.call_count == mock_config.MQTT_MAX_RETRIES
        assert mock_client.disconnect.call_count == mock_config.MQTT_MAX_RETRIES
        assert mock_client.loop_stop.call_count == mock_config.MQTT_MAX_RETRIES
        assert client._connected is False
        assert client._session_active is False
        assert client.publish_status({"wire_connected": True}) is False
        mock_client.publish.assert_not_called()

    @pytest.mark.asyncio
    @patch("netgear_lte2mqtt.mqtt_client.Client")
    async def test_connect_pre_connack_disconnect_retries_and_raises(
        self, mock_client_cls: MagicMock, mock_config: Config
    ) -> None:
        # Regression: Verify pre-CONNACK disconnect fails fast, cleans up loop per attempt, and raises ConnectionError
        mock_client = mock_client_cls.return_value
        client = MqttClient(mock_config)
        mock_client.loop_start.side_effect = lambda: client._on_disconnect(None, None, None, 1)

        with patch("asyncio.sleep", return_value=None), pytest.raises(ConnectionError, match="CONNACK"):
            await client.connect()

        assert mock_client.disconnect.call_count == mock_config.MQTT_MAX_RETRIES
        assert mock_client.loop_stop.call_count == mock_config.MQTT_MAX_RETRIES
        assert client._connected is False
        assert client._session_active is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("use_stop_event", [False, True])
    @patch("netgear_lte2mqtt.mqtt_client.Client")
    async def test_connect_connack_timeout_stops_loop_and_raises(
        self, mock_client_cls: MagicMock, mock_config: Config, *, use_stop_event: bool
    ) -> None:
        # Regression: Verify CONNACK timeout stops loop per attempt and raises TimeoutError after max retries
        mock_client = mock_client_cls.return_value
        timeout_config = replace(mock_config, MQTT_CONNECTION_TIMEOUT=0, MQTT_MAX_RETRIES=2)
        client = MqttClient(timeout_config)
        stop_event = asyncio.Event() if use_stop_event else None

        with (
            patch("asyncio.sleep", return_value=None),
            patch("netgear_lte2mqtt.mqtt_client.MAX_BACKOFF_SECONDS", 0),
            pytest.raises(TimeoutError, match="CONNACK"),
        ):
            await client.connect(stop_event=stop_event)

        assert mock_client.loop_start.call_count == 2
        assert mock_client.disconnect.call_count == 2
        assert mock_client.loop_stop.call_count == 2
        assert client._connected is False
        assert client._session_active is False

    @pytest.mark.asyncio
    @patch("netgear_lte2mqtt.mqtt_client.Client")
    async def test_connect_stop_event_before_connect_exits_cleanly(
        self, mock_client_cls: MagicMock, mock_config: Config
    ) -> None:
        # Regression: Verify stop_event already set before connect() exits cleanly without connecting
        mock_client = mock_client_cls.return_value
        client = MqttClient(mock_config)
        stop_event = asyncio.Event()
        stop_event.set()

        await client.connect(stop_event=stop_event)

        mock_client.connect.assert_not_called()
        mock_client.loop_start.assert_not_called()
        assert client._connected is False
        assert client._session_active is False

    @pytest.mark.asyncio
    @patch("netgear_lte2mqtt.mqtt_client.Client")
    async def test_connect_stop_event_during_socket_connect_disconnects_without_loop(
        self, mock_client_cls: MagicMock, mock_config: Config
    ) -> None:
        # Regression: Verify stop_event set during to_thread(connect) disconnects without calling loop_start()
        mock_client = mock_client_cls.return_value
        client = MqttClient(mock_config)
        stop_event = asyncio.Event()

        def set_stop_on_connect(*_args: object, **_kwargs: object) -> None:
            stop_event.set()

        mock_client.connect.side_effect = set_stop_on_connect

        await client.connect(stop_event=stop_event)

        mock_client.disconnect.assert_called_once()
        mock_client.loop_start.assert_not_called()
        mock_client.loop_stop.assert_not_called()
        assert client._connected is False
        assert client._session_active is False

    @pytest.mark.asyncio
    @patch("netgear_lte2mqtt.mqtt_client.Client")
    async def test_connect_stop_event_while_awaiting_connack_stops_loop(
        self, mock_client_cls: MagicMock, mock_config: Config
    ) -> None:
        # Regression: Verify stop_event set while awaiting CONNACK disconnects, stops loop, and exits cleanly
        mock_client = mock_client_cls.return_value
        client = MqttClient(mock_config)
        stop_event = asyncio.Event()
        loop = asyncio.get_running_loop()

        mock_client.loop_start.side_effect = lambda: loop.call_soon(stop_event.set)

        await client.connect(stop_event=stop_event)

        mock_client.disconnect.assert_called_once()
        mock_client.loop_stop.assert_called_once()
        assert client._connected is False
        assert client._session_active is False

    @pytest.mark.asyncio
    @patch("netgear_lte2mqtt.mqtt_client.Client")
    async def test_connect_stop_event_on_final_failed_retry_exits_cleanly(
        self, mock_client_cls: MagicMock, mock_config: Config
    ) -> None:
        # Regression: Verify stop_event set on the final failed retry exits cleanly without raising
        mock_client = mock_client_cls.return_value
        single_retry_config = replace(mock_config, MQTT_MAX_RETRIES=1)
        client = MqttClient(single_retry_config)
        stop_event = asyncio.Event()

        def fail_and_stop(*_args: object, **_kwargs: object) -> None:
            stop_event.set()
            raise RuntimeError("Broker down")

        mock_client.connect.side_effect = fail_and_stop

        await client.connect(stop_event=stop_event)

        assert mock_client.connect.call_count == 1
        mock_client.loop_start.assert_not_called()
        assert client._connected is False
        assert client._session_active is False

    @pytest.mark.asyncio
    @patch("netgear_lte2mqtt.mqtt_client.Client")
    async def test_connect_stop_event_during_retry_backoff_exits_cleanly(
        self, mock_client_cls: MagicMock, mock_config: Config
    ) -> None:
        # Regression: Verify stop_event set during retry backoff aborts connect() cleanly without a second attempt
        mock_client = mock_client_cls.return_value
        mock_client.connect.side_effect = RuntimeError("Transient")
        client = MqttClient(mock_config)

        class BackoffStopEvent(asyncio.Event):
            async def wait(self) -> Literal[True]:
                self.set()
                await super().wait()
                return True

        stop_event = BackoffStopEvent()

        await client.connect(stop_event=stop_event)

        assert mock_client.connect.call_count == 1
        mock_client.loop_start.assert_not_called()
        assert client._connected is False
        assert client._session_active is False

    def test_on_pre_connect_clears_queued_qos1_messages(self, mock_config: Config) -> None:
        # Regression: Verify real paho Client queued QoS 1 messages are discarded before reconnect
        # with MQTT_ERR_CONN_LOST and _set_as_published() so stale telemetry is never replayed
        client = MqttClient(mock_config)
        assert client._client.on_pre_connect == client._on_pre_connect

        info = client._client.publish(mock_config.MQTT_TOPIC, json.dumps({"wire_connected": True}), qos=1)
        client._client._inflight_messages = 1
        assert len(client._client._out_messages) == 1
        assert info._published is False

        client._on_pre_connect(client._client, None)

        assert len(client._client._out_messages) == 0
        assert client._client._inflight_messages == 0
        assert info.rc == MQTTErrorCode.MQTT_ERR_CONN_LOST
        assert info._published is True
        with pytest.raises(RuntimeError, match="The connection was lost"):
            info.wait_for_publish(timeout=0.05)
        with pytest.raises(RuntimeError, match="The connection was lost"):
            info.is_published()

        # Mocked clients without dict _out_messages should be safely ignored
        client._on_pre_connect(MagicMock(), None)

    @patch("netgear_lte2mqtt.mqtt_client.Client")
    def test_publish_status_wait_timeout_returns_false_and_logs_error(
        self, mock_client_cls: MagicMock, mock_config: Config, caplog: pytest.LogCaptureFixture
    ) -> None:
        # Regression: Verify publish_status(..., wait=True) returns False and logs ERROR on wait_for_publish timeout
        mock_client = mock_client_cls.return_value
        mock_msg_info = MagicMock()
        mock_msg_info.__getitem__.side_effect = lambda idx: 0 if idx == 0 else None
        mock_msg_info.is_published.return_value = False
        mock_client.publish.return_value = mock_msg_info
        client = MqttClient(mock_config)

        with caplog.at_level(logging.ERROR, logger="netgear_lte2mqtt.mqtt_client"):
            published = client.publish_status({}, wait=True)

        assert published is False
        mock_msg_info.wait_for_publish.assert_called_once_with(timeout=PUBLISH_TIMEOUT_SECONDS)
        mock_msg_info.is_published.assert_called_once()
        errors = [record.getMessage() for record in caplog.records if record.levelno == logging.ERROR]
        assert len(errors) == 1
        assert mock_config.MQTT_TOPIC in errors[0]

    @patch("netgear_lte2mqtt.mqtt_client.Client")
    def test_setup_tls_enabled(self, mock_client_cls: MagicMock, mock_config: Config) -> None:
        # Verify TLS client protocol, custom CA certificate path, and certificate validation
        mock_client = mock_client_cls.return_value
        tls_config = replace(
            mock_config,
            MQTT_PORT=8883,
            MQTT_TLS=True,
            MQTT_VALIDATE_CERT=True,
            MQTT_CA_CERT_PATH="/path/to/ca.crt",
        )

        MqttClient(tls_config)

        mock_client.tls_set.assert_called_once_with(
            ca_certs="/path/to/ca.crt",
            cert_reqs=ssl.CERT_REQUIRED,
            tls_version=ssl.PROTOCOL_TLS_CLIENT,
        )
        mock_client.tls_insecure_set.assert_called_once_with(False)

    @patch("netgear_lte2mqtt.mqtt_client.Client")
    def test_setup_tls_without_cert_validation(self, mock_client_cls: MagicMock, mock_config: Config) -> None:
        # Regression: Verify MQTT_VALIDATE_CERT=False sets cert_reqs=ssl.CERT_NONE for self-signed certs
        mock_client = mock_client_cls.return_value
        tls_config = replace(
            mock_config,
            MQTT_PORT=8883,
            MQTT_TLS=True,
            MQTT_VALIDATE_CERT=False,
        )

        MqttClient(tls_config)

        mock_client.tls_set.assert_called_once_with(
            ca_certs=None,
            cert_reqs=ssl.CERT_NONE,
            tls_version=ssl.PROTOCOL_TLS_CLIENT,
        )
        mock_client.tls_insecure_set.assert_called_once_with(True)

    @pytest.mark.asyncio
    async def test_connect_retries_close_paho_sockpair_without_resource_warning(self, mock_config: Config) -> None:
        # Regression: Verify failed connect retries with a real paho Client close _sockpairR/_sockpairW
        # before the next loop_start() so loopback sockets are not leaked or flagged with ResourceWarning
        async def hold_without_connack(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                while await _read_mqtt_packet(reader) is not None:
                    pass
            except OSError:
                pass
            finally:
                writer.close()
                with contextlib.suppress(OSError):
                    await writer.wait_closed()

        server = await asyncio.start_server(hold_without_connack, "127.0.0.1", 0)
        try:
            port = server.sockets[0].getsockname()[1]
            retry_config = replace(
                mock_config,
                MQTT_HOST="127.0.0.1",
                MQTT_PORT=port,
                MQTT_CONNECTION_TIMEOUT=1,
                MQTT_MAX_RETRIES=3,
            )
            client = MqttClient(retry_config)
            # Keep real TCP connect timeout positive while _wait_for_connack times out immediately
            client._config = replace(retry_config, MQTT_CONNECTION_TIMEOUT=0)

            original_abort = MqttClient._abort_attempt
            closed_after_abort: list[tuple[bool, bool]] = []

            def spy_abort(self_client: MqttClient, *, loop_started: bool) -> None:
                sock_r = self_client._client._sockpairR
                sock_w = self_client._client._sockpairW
                assert sock_r is not None
                assert sock_w is not None
                assert sock_r.fileno() != -1
                assert sock_w.fileno() != -1
                original_abort(self_client, loop_started=loop_started)
                closed_after_abort.append((sock_r.fileno() == -1, sock_w.fileno() == -1))

            with (
                patch.object(MqttClient, "_abort_attempt", spy_abort),
                patch("asyncio.sleep", return_value=None),
                pytest.raises(TimeoutError, match="CONNACK"),
            ):
                await client.connect()

            assert closed_after_abort == [(True, True), (True, True), (True, True)]
            assert client._client._sockpairR is None
            assert client._client._sockpairW is None
            assert client._client._sock is None
        finally:
            server.close()
            await server.wait_closed()

        gc.collect()

    @pytest.mark.asyncio
    async def test_connect_connack_refusal_retry_and_disconnect_close_paho_sockpair(self, mock_config: Config) -> None:
        # Regression: Verify real paho Client closes _sockpairR/_sockpairW after a CONNACK refusal retry
        # and after disconnect() so neither retry nor reconnect-after-disconnect leaks sockets
        connections = 0

        async def handle_mqtt(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            nonlocal connections
            connections += 1
            attempt = connections
            try:
                connect_pkt = await _read_mqtt_packet(reader)
                if connect_pkt is None:
                    return
                if attempt == 1:
                    # MQTT v5 CONNACK: flags=0, reason_code=135 (Not Authorized), properties_len=0
                    writer.write(b"\x20\x03\x00\x87\x00")
                    await writer.drain()
                    return

                # MQTT v5 CONNACK: flags=0, reason_code=0 (Success), properties_len=0
                writer.write(b"\x20\x03\x00\x00\x00")
                await writer.drain()

                while (packet := await _read_mqtt_packet(reader)) is not None:
                    header, body = packet
                    packet_type = header & 0xF0
                    if packet_type == 0x30 and (header & 0x06) == 0x02:
                        topic_len = int.from_bytes(body[:2], "big")
                        mid_bytes = body[2 + topic_len : 4 + topic_len]
                        writer.write(b"\x40\x02" + mid_bytes)
                        await writer.drain()
                    elif packet_type == 0xE0:
                        break
            except OSError:
                pass
            finally:
                writer.close()
                with contextlib.suppress(OSError):
                    await writer.wait_closed()

        server = await asyncio.start_server(handle_mqtt, "127.0.0.1", 0)
        try:
            port = server.sockets[0].getsockname()[1]
            client_config = replace(
                mock_config,
                MQTT_HOST="127.0.0.1",
                MQTT_PORT=port,
                MQTT_CONNECTION_TIMEOUT=5,
                MQTT_MAX_RETRIES=2,
            )
            client = MqttClient(client_config)

            with patch("asyncio.sleep", return_value=None):
                await client.connect()

            sock_r = client._client._sockpairR
            sock_w = client._client._sockpairW
            assert sock_r is not None
            assert sock_w is not None
            assert sock_r.fileno() != -1
            assert sock_w.fileno() != -1

            await asyncio.to_thread(client.disconnect)
            assert sock_r.fileno() == -1
            assert sock_w.fileno() == -1
            assert client._client._sockpairR is None
            assert client._client._sockpairW is None
            assert client._client._sock is None
            del sock_r, sock_w

            # Verify a subsequent connect() -> disconnect() cycle also leaves zero unclosed sockets
            await client.connect()
            await asyncio.to_thread(client.disconnect)
            assert client._client._sockpairR is None
            assert client._client._sockpairW is None
            assert client._client._sock is None
        finally:
            server.close()
            await server.wait_closed()

        gc.collect()
        assert connections == 3


def _mock_connack_on_loop_start(mock_client: MagicMock, client: MqttClient, reason_code: int = 0) -> None:
    """Configures mock loop_start to emit _on_connect with reason_code."""
    mock_client.loop_start.side_effect = lambda: client._on_connect(None, None, None, reason_code)


async def _read_mqtt_packet(reader: asyncio.StreamReader) -> tuple[int, bytes] | None:
    """Reads one MQTT packet from a loopback stream, returning (header_byte, body) or None on EOF."""
    try:
        header = await reader.readexactly(1)
    except asyncio.IncompleteReadError:
        return None

    remaining_length = 0
    multiplier = 1
    while True:
        try:
            encoded_byte = (await reader.readexactly(1))[0]
        except asyncio.IncompleteReadError:
            return None
        remaining_length += (encoded_byte & 0x7F) * multiplier
        if (encoded_byte & 0x80) == 0:
            break
        multiplier *= 128

    try:
        body = await reader.readexactly(remaining_length)
    except asyncio.IncompleteReadError:
        return None
    return header[0], body
