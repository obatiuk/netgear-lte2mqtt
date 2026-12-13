import asyncio
import logging
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from netgear_lte2mqtt import app as app_module
from netgear_lte2mqtt.app import (
    INITIAL_PLACEHOLDER_MAX_ATTEMPTS,
    MonitorApp,
    _format_seconds,
    _resolve_topic,
    check_health,
)
from netgear_lte2mqtt.config import Config, ConfigError


class TestMonitorApp:
    @pytest.fixture(autouse=True)
    def heartbeat_file(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        """Isolates readiness file operations to a per-test temporary path."""
        path = tmp_path / "healthcheck"
        monkeypatch.setattr(app_module, "HEARTBEAT_FILE", path)
        return path

    @pytest.mark.asyncio
    @patch("netgear_lte2mqtt.app.MqttClient")
    @patch("netgear_lte2mqtt.app.ModemClient")
    async def test_run_cycle(self, mock_modem_cls: MagicMock, mock_mqtt_cls: MagicMock, mock_config: Config) -> None:
        # Verify full poll-and-publish lifecycle and clean disconnect on stop
        # Setup mocks
        mock_mqtt = mock_mqtt_cls.return_value
        mock_mqtt.connect = AsyncMock()  # IMPORTANT: connect is async

        expected_status = {"wire_connected": True, "upstream": "Wired"}
        mock_modem = mock_modem_cls.return_value
        mock_modem.login = AsyncMock()  # IMPORTANT: login is async
        mock_modem.get_status = AsyncMock(return_value=expected_status)

        app = MonitorApp(mock_config)

        def stop_on_publish(*_args: Any, **_kwargs: Any) -> bool:
            app.stop()
            return True

        mock_mqtt.publish_status.side_effect = stop_on_publish

        await app.run()

        # Verify interactions
        mock_mqtt.connect.assert_called_once()
        mock_modem.login.assert_called_once()
        # Should have published status at least once
        assert mock_mqtt.publish_status.called
        mock_mqtt.publish_status.assert_any_call(expected_status)
        mock_mqtt.disconnect.assert_called_once()

    @pytest.mark.asyncio
    @patch("netgear_lte2mqtt.app.MqttClient")
    @patch("netgear_lte2mqtt.app.ModemClient")
    async def test_run_resolves_topic_placeholders_without_double_poll(
        self, mock_modem_cls: MagicMock, mock_mqtt_cls: MagicMock, mock_config: Config
    ) -> None:
        # Verify dynamic MQTT_TOPIC placeholders resolve before MQTT connect and reuse initial status
        # Setup mocks with placeholders in MQTT_TOPIC
        placeholder_config = replace(mock_config, MQTT_TOPIC="netgear-lte2mqtt/{model}/{serial_number}/state")
        mock_mqtt = mock_mqtt_cls.return_value
        mock_mqtt.connect = AsyncMock()

        expected_status = {"model": "LB1120", "serial_number": "SN123", "wire_connected": True}
        mock_modem = mock_modem_cls.return_value
        mock_modem.login = AsyncMock()
        mock_modem.get_status = AsyncMock(return_value=expected_status)

        app = MonitorApp(placeholder_config)

        def stop_on_publish(*_args: Any, **_kwargs: Any) -> bool:
            app.stop()
            return True

        mock_mqtt.publish_status.side_effect = stop_on_publish

        await app.run()

        # Verify topic placeholders were resolved before connecting to MQTT and initial status was reused
        mock_mqtt.set_topic.assert_called_once_with("netgear-lte2mqtt/LB1120/SN123/state")
        mock_mqtt.connect.assert_called_once()
        assert mock_modem.get_status.call_count == 1
        mock_mqtt.publish_status.assert_called_once_with(expected_status)

    @pytest.mark.asyncio
    @patch("netgear_lte2mqtt.app.MqttClient")
    @patch("netgear_lte2mqtt.app.ModemClient")
    async def test_placeholder_resolution_failure_raises_error(
        self, mock_modem_cls: MagicMock, mock_mqtt_cls: MagicMock, mock_config: Config
    ) -> None:
        # Verify startup aborts before MQTT connection if dynamic topic placeholders cannot be resolved
        placeholder_config = replace(mock_config, MQTT_TOPIC="netgear-lte2mqtt/{model}/state")
        mock_mqtt = mock_mqtt_cls.return_value
        mock_mqtt.connect = AsyncMock()

        mock_modem = mock_modem_cls.return_value
        mock_modem.login = AsyncMock()
        mock_modem.get_status = AsyncMock(return_value=None)

        app = MonitorApp(placeholder_config)
        with (
            patch.object(app_module, "INITIAL_PLACEHOLDER_RETRY_DELAY", 0),
            pytest.raises(RuntimeError, match="Failed to resolve MQTT_TOPIC") as exc_info,
        ):
            await app.run()

        assert exc_info.value.__cause__ is not None
        assert mock_modem.get_status.call_count == INITIAL_PLACEHOLDER_MAX_ATTEMPTS
        mock_mqtt.connect.assert_not_called()

    @pytest.mark.asyncio
    @patch("netgear_lte2mqtt.app.MqttClient")
    async def test_poll_and_resolve_topic_accept_mapping(self, mock_mqtt_cls: MagicMock, mock_config: Config) -> None:
        # Verify topic resolution and status polling accept generic read-only Mapping inputs
        mock_mqtt = mock_mqtt_cls.return_value
        readonly_status = MappingProxyType(
            {
                "model": "LB1120",
                "serial_number": "SN0000000000",
                "wire_connected": True,
                "mobile_connected": False,
                "upstream": "Wired",
                "connection_text": "Connected",
                "roaming": False,
            }
        )
        assert _resolve_topic("netgear-lte2mqtt/{model}/state", readonly_status) == "netgear-lte2mqtt/LB1120/state"

        app = MonitorApp(mock_config)
        await app._poll_and_publish(prefetched_status=readonly_status)
        mock_mqtt.publish_status.assert_called_once_with(readonly_status)

    def test_resolve_topic_missing_field_raises_error(self) -> None:
        # Verify _resolve_topic raises RuntimeError when a required placeholder value is None
        with pytest.raises(RuntimeError, match="modem did not return 'model'"):
            _resolve_topic("netgear-lte2mqtt/{model}/state", {"wire_connected": True, "model": None})

    @pytest.mark.parametrize(
        "bad_value",
        [
            "",
            "   ",
            "Nighthawk M1",
            "M1+Pro",
            "M1#1",
            "MR1100/EU",
            "M1\x00",
            "M1{bad}",
            "M1}bad",
        ],
    )
    def test_resolve_topic_rejects_invalid_placeholder_values(self, bad_value: str) -> None:
        # Regression: Verify _resolve_topic rejects empty, whitespace, wildcard, separator, null, and brace values
        with pytest.raises(RuntimeError, match="Cannot resolve MQTT_TOPIC"):
            _resolve_topic("netgear-lte2mqtt/{model}/state", {"model": bad_value})

    def test_resolve_topic_trims_valid_placeholder_whitespace(self) -> None:
        # Regression: Verify _resolve_topic strips leading and trailing whitespace from valid placeholder values
        resolved = _resolve_topic(
            "netgear-lte2mqtt/{model}/{serial_number}/state",
            {"model": " LM1200 ", "serial_number": " SN12345 "},
        )
        assert resolved == "netgear-lte2mqtt/LM1200/SN12345/state"

    def test_resolve_topic_chains_config_error_on_invalid_resolved_topic(self) -> None:
        # Regression: Verify _resolve_topic validates resolved topics with validate_mqtt_topic and chains ConfigError
        with pytest.raises(RuntimeError) as exc_info:
            _resolve_topic("netgear-lte2mqtt/{model}/+/state", {"model": "LM1200"})
        assert isinstance(exc_info.value.__cause__, ConfigError)

    def test_format_seconds(self) -> None:
        # Verify singular and plural unit formatting for interval durations
        assert _format_seconds(3661) == "1 hour 1 minute and 1 second"
        assert _format_seconds(60) == "0 hours 1 minute and 0 seconds"

    @pytest.mark.asyncio
    @patch("netgear_lte2mqtt.app.MqttClient")
    @patch("netgear_lte2mqtt.app.ModemClient")
    async def test_initial_login_failure_on_static_topic_continues_polling(
        self, mock_modem_cls: MagicMock, mock_mqtt_cls: MagicMock, mock_config: Config
    ) -> None:
        # Verify static topic startup survives initial modem unreachability and publishes empty state
        mock_mqtt = mock_mqtt_cls.return_value
        mock_mqtt.connect = AsyncMock()

        mock_modem = mock_modem_cls.return_value
        mock_modem.login = AsyncMock(side_effect=Exception("Modem rebooting"))
        mock_modem.get_status = AsyncMock(return_value=None)

        app = MonitorApp(mock_config)

        def stop_on_publish(*_args: Any, **_kwargs: Any) -> bool:
            app.stop()
            return True

        mock_mqtt.publish_status.side_effect = stop_on_publish

        await app.run()

        mock_mqtt.connect.assert_called_once()
        mock_mqtt.publish_status.assert_called_with({})

    @pytest.mark.asyncio
    @patch("netgear_lte2mqtt.app.MqttClient")
    @patch("netgear_lte2mqtt.app.ModemClient")
    async def test_state_transition_and_recovery_logging(
        self,
        mock_modem_cls: MagicMock,
        mock_mqtt_cls: MagicMock,
        mock_config: Config,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        # Verify state change and connection recovery transitions are logged at INFO level
        mock_mqtt = mock_mqtt_cls.return_value
        mock_mqtt.publish_status.return_value = False

        mock_modem = mock_modem_cls.return_value
        state_wired = {
            "wire_connected": True,
            "mobile_connected": False,
            "upstream": "Wired",
            "connection_text": "Connected",
            "roaming": False,
        }
        state_lte = {
            "wire_connected": False,
            "mobile_connected": True,
            "upstream": "Mobile",
            "connection_text": "Connected",
            "roaming": False,
        }
        mock_modem.get_status = AsyncMock(side_effect=[state_wired, state_lte, None, None, state_wired])

        app = MonitorApp(mock_config)
        app._modem_client = mock_modem

        with caplog.at_level(logging.DEBUG, logger="netgear_lte2mqtt.app"):
            for _ in range(5):
                await app._poll_and_publish()

        info_messages = [record.getMessage() for record in caplog.records if record.levelno == logging.INFO]
        warning_messages = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
        debug_messages = [record.getMessage() for record in caplog.records if record.levelno == logging.DEBUG]
        assert any("Modem state changed" in msg for msg in info_messages)
        assert any("Modem connection restored" in msg for msg in info_messages)
        assert len(warning_messages) == 1
        assert any("Modem remains unreachable" in msg for msg in debug_messages)

    def test_healthcheck_lifecycle_and_oserror(self, mock_config: Config, tmp_path: Path) -> None:
        # Verify readiness file creation on startup and removal on cleanup
        app = MonitorApp(mock_config)

        assert check_health() is False

        app._set_healthy(True)
        assert check_health() is True

        app._cleanup()
        assert check_health() is False

        # Verify OSError is caught and does not crash the daemon
        bad_path = tmp_path / "nonexistent_dir" / "healthcheck"
        with patch.object(app_module, "HEARTBEAT_FILE", bad_path):
            app._set_healthy(True)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "mqtt_topic",
        [
            "netgear-lte2mqtt/state",
            "netgear-lte2mqtt/{model}/state",
        ],
    )
    @patch("netgear_lte2mqtt.app.MqttClient")
    @patch("netgear_lte2mqtt.app.ModemClient")
    async def test_marks_healthy_before_external_startup_calls(
        self,
        mock_modem_cls: MagicMock,
        mock_mqtt_cls: MagicMock,
        mock_config: Config,
        heartbeat_file: Path,
        mqtt_topic: str,
    ) -> None:
        # Verify readiness file exists before MQTT or modem network calls and is removed on shutdown
        config = replace(mock_config, MQTT_TOPIC=mqtt_topic)
        observed_during_startup: list[bool] = []

        mock_mqtt = mock_mqtt_cls.return_value
        mock_modem = mock_modem_cls.return_value
        app = MonitorApp(config)

        async def record_on_mqtt_connect(*_args: Any, **_kwargs: Any) -> None:
            observed_during_startup.append(heartbeat_file.is_file())

        async def record_on_modem_login() -> None:
            observed_during_startup.append(heartbeat_file.is_file())

        mock_mqtt.connect = AsyncMock(side_effect=record_on_mqtt_connect)
        mock_modem.login = AsyncMock(side_effect=record_on_modem_login)
        mock_modem.get_status = AsyncMock(return_value={"model": "LB1120", "wire_connected": True})

        def stop_on_publish(*_args: Any, **_kwargs: Any) -> bool:
            app.stop()
            return True

        mock_mqtt.publish_status.side_effect = stop_on_publish

        await app.run()

        assert observed_during_startup == [True, True]
        assert heartbeat_file.is_file() is False

    @pytest.mark.asyncio
    @patch("netgear_lte2mqtt.app.MqttClient")
    async def test_bootstrap_failure(self, mock_mqtt_cls: MagicMock, mock_config: Config) -> None:
        # Verify critical MQTT connection failure propagates during startup
        # Simulate critical connection error during bootstrap
        mock_mqtt = mock_mqtt_cls.return_value
        mock_mqtt.connect = AsyncMock(side_effect=RuntimeError("MQTT Connection Failed"))

        app = MonitorApp(mock_config)
        with pytest.raises(RuntimeError, match="MQTT Connection Failed"):
            await app.run()

    @pytest.mark.asyncio
    @patch("netgear_lte2mqtt.app.MqttClient")
    @patch("netgear_lte2mqtt.app.ModemClient")
    async def test_run_modem_unavailable(
        self, mock_modem_cls: MagicMock, mock_mqtt_cls: MagicMock, mock_config: Config
    ) -> None:
        # Verify unreachable modem publishes empty status payload to clear stale state
        mock_mqtt = mock_mqtt_cls.return_value
        mock_mqtt.connect = AsyncMock()

        mock_modem = mock_modem_cls.return_value
        mock_modem.login = AsyncMock()
        # Modem returns None (error)
        mock_modem.get_status = AsyncMock(return_value=None)

        app = MonitorApp(mock_config)

        def stop_on_publish(*_args: Any, **_kwargs: Any) -> bool:
            app.stop()
            return True

        mock_mqtt.publish_status.side_effect = stop_on_publish

        await app.run()

        # Should publish empty dict when modem is unreachable
        mock_mqtt.publish_status.assert_any_call({})

    @pytest.mark.asyncio
    @patch("netgear_lte2mqtt.app.MqttClient")
    @patch("netgear_lte2mqtt.app.ModemClient")
    async def test_stop_during_startup_aborts_before_polling(
        self, mock_modem_cls: MagicMock, mock_mqtt_cls: MagicMock, mock_config: Config
    ) -> None:
        # Regression: Verify shutdown signal during MQTT startup exits cleanly without polling and removes readiness
        mock_mqtt = mock_mqtt_cls.return_value
        mock_modem = mock_modem_cls.return_value
        mock_modem.login = AsyncMock()
        app = MonitorApp(mock_config)

        async def stop_during_connect(*_args: Any, **_kwargs: Any) -> None:
            app.stop()

        mock_mqtt.connect = AsyncMock(side_effect=stop_during_connect)

        await app.run()
        assert check_health() is False

        mock_modem.login.assert_not_awaited()
        mock_mqtt.publish_status.assert_not_called()
        mock_mqtt.disconnect.assert_called_once()

    @pytest.mark.asyncio
    @patch("netgear_lte2mqtt.app.MqttClient")
    @patch("netgear_lte2mqtt.app.ModemClient")
    async def test_stop_before_dynamic_topic_skips_modem_and_mqtt(
        self, mock_modem_cls: MagicMock, mock_mqtt_cls: MagicMock, mock_config: Config
    ) -> None:
        # Regression: Verify app.stop() set before _initialize_dynamic_topic() exits cleanly without modem or MQTT calls
        placeholder_config = replace(mock_config, MQTT_TOPIC="netgear-lte2mqtt/{model}/state")
        mock_mqtt = mock_mqtt_cls.return_value
        mock_mqtt.connect = AsyncMock()
        mock_modem = mock_modem_cls.return_value
        mock_modem.login = AsyncMock()
        mock_modem.get_status = AsyncMock(return_value={"model": "LB1120"})

        app = MonitorApp(placeholder_config)
        app.stop()

        await app.run()
        assert check_health() is False

        mock_modem.login.assert_not_awaited()
        mock_modem.get_status.assert_not_awaited()
        mock_mqtt.connect.assert_not_called()
        mock_mqtt.publish_status.assert_not_called()
        mock_mqtt.disconnect.assert_called_once()

    @pytest.mark.asyncio
    @patch("netgear_lte2mqtt.app.MqttClient")
    @patch("netgear_lte2mqtt.app.ModemClient")
    async def test_stop_during_dynamic_topic_failure_aborts_without_sleeping_or_raising(
        self, mock_modem_cls: MagicMock, mock_mqtt_cls: MagicMock, mock_config: Config
    ) -> None:
        # Regression: Verify app.stop() during _initialize_dynamic_topic() failure aborts cleanly without retry or error
        placeholder_config = replace(mock_config, MQTT_TOPIC="netgear-lte2mqtt/{model}/state")
        mock_mqtt = mock_mqtt_cls.return_value
        mock_mqtt.connect = AsyncMock()
        mock_modem = mock_modem_cls.return_value
        mock_modem.login = AsyncMock()

        app = MonitorApp(placeholder_config)

        async def fail_and_stop() -> dict[str, Any] | None:
            app.stop()
            return None

        mock_modem.get_status = AsyncMock(side_effect=fail_and_stop)

        with patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
            await app.run()
            assert check_health() is False

        mock_sleep.assert_not_awaited()
        assert mock_modem.get_status.call_count == 1
        mock_mqtt.connect.assert_not_called()
        mock_mqtt.publish_status.assert_not_called()
        mock_mqtt.disconnect.assert_called_once()

    @pytest.mark.asyncio
    @patch("netgear_lte2mqtt.app.MqttClient")
    @patch("netgear_lte2mqtt.app.ModemClient")
    async def test_stop_during_dynamic_topic_retry_backoff_wakes_immediately(
        self, mock_modem_cls: MagicMock, mock_mqtt_cls: MagicMock, mock_config: Config
    ) -> None:
        # Regression: Verify app.stop() interrupts _initialize_dynamic_topic() retry wait immediately
        placeholder_config = replace(mock_config, MQTT_TOPIC="netgear-lte2mqtt/{model}/state")
        mock_mqtt = mock_mqtt_cls.return_value
        mock_mqtt.connect = AsyncMock()
        mock_modem = mock_modem_cls.return_value
        mock_modem.login = AsyncMock()

        app = MonitorApp(placeholder_config)

        async def fail_then_schedule_stop() -> dict[str, Any] | None:
            asyncio.get_running_loop().call_soon(app.stop)
            return None

        mock_modem.get_status = AsyncMock(side_effect=fail_then_schedule_stop)

        with patch.object(app_module, "INITIAL_PLACEHOLDER_RETRY_DELAY", 10):
            await asyncio.wait_for(app.run(), timeout=0.5)
            assert check_health() is False

        assert mock_modem.get_status.call_count == 1
        mock_mqtt.connect.assert_not_called()
        mock_mqtt.publish_status.assert_not_called()
        mock_mqtt.disconnect.assert_called_once()

    @pytest.mark.asyncio
    @patch("netgear_lte2mqtt.app.MqttClient")
    @patch("netgear_lte2mqtt.app.ModemClient")
    async def test_stop_during_successful_dynamic_topic_skips_mqtt_connect(
        self, mock_modem_cls: MagicMock, mock_mqtt_cls: MagicMock, mock_config: Config
    ) -> None:
        # Regression: Verify app.stop() during successful _initialize_dynamic_topic() skips mqtt.connect() and publish
        placeholder_config = replace(mock_config, MQTT_TOPIC="netgear-lte2mqtt/{model}/state")
        mock_mqtt = mock_mqtt_cls.return_value
        mock_mqtt.connect = AsyncMock()
        mock_modem = mock_modem_cls.return_value
        mock_modem.login = AsyncMock()

        app = MonitorApp(placeholder_config)

        async def succeed_and_stop() -> dict[str, Any]:
            app.stop()
            return {"model": "LB1120", "wire_connected": True}

        mock_modem.get_status = AsyncMock(side_effect=succeed_and_stop)

        await app.run()
        assert check_health() is False

        mock_mqtt.connect.assert_not_called()
        mock_mqtt.publish_status.assert_not_called()
        mock_mqtt.disconnect.assert_called_once()

    @pytest.mark.asyncio
    @patch("netgear_lte2mqtt.app.MqttClient")
    @patch("netgear_lte2mqtt.app.ModemClient")
    async def test_stale_prefetched_status_discarded_after_delayed_mqtt_connect(
        self,
        mock_modem_cls: MagicMock,
        mock_mqtt_cls: MagicMock,
        mock_config: Config,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        # Regression: Verify MQTT connect lasting >= MQTT_PUBLISH_INTERVAL discards stale prefetch and polls fresh data
        placeholder_config = replace(
            mock_config,
            MQTT_TOPIC="netgear-lte2mqtt/{model}/state",
            MQTT_PUBLISH_INTERVAL=30,
        )
        stale_status = {"model": "LB1120", "wire_connected": True, "upstream": "Wired"}
        fresh_status = {"model": "LB1120", "wire_connected": False, "upstream": "Mobile"}

        mock_mqtt = mock_mqtt_cls.return_value
        mock_modem = mock_modem_cls.return_value
        mock_modem.login = AsyncMock()
        mock_modem.get_status = AsyncMock(side_effect=[stale_status, fresh_status])

        now = 100.0

        def fake_monotonic() -> float:
            return now

        async def slow_connect(*_args: Any, **_kwargs: Any) -> None:
            nonlocal now
            now += placeholder_config.MQTT_PUBLISH_INTERVAL

        mock_mqtt.connect = AsyncMock(side_effect=slow_connect)
        app = MonitorApp(placeholder_config)

        def stop_on_publish(*_args: Any, **_kwargs: Any) -> bool:
            app.stop()
            return True

        mock_mqtt.publish_status.side_effect = stop_on_publish

        with (
            patch("time.monotonic", side_effect=fake_monotonic),
            caplog.at_level(logging.DEBUG, logger="netgear_lte2mqtt.app"),
        ):
            await app.run()

        assert mock_modem.get_status.call_count == 2
        mock_mqtt.publish_status.assert_called_once_with(fresh_status)
        debug_messages = [record.getMessage() for record in caplog.records if record.levelno == logging.DEBUG]
        assert any("fresh status" in msg for msg in debug_messages)

    @pytest.mark.asyncio
    @patch("netgear_lte2mqtt.app.MqttClient")
    async def test_cleanup(self, mock_mqtt_cls: MagicMock, mock_config: Config) -> None:
        # Verify _cleanup disconnects the MQTT client
        mock_mqtt = mock_mqtt_cls.return_value
        app = MonitorApp(mock_config)

        # Trigger cleanup directly or via stop
        app._cleanup()
        mock_mqtt.disconnect.assert_called_once()
