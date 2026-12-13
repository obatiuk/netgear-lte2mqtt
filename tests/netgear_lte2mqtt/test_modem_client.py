from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from eternalegypt import Error as EternalEgyptError

from netgear_lte2mqtt.config import Config
from netgear_lte2mqtt.modem_client import MAX_STATUS_ATTEMPTS, STATUS_FIELDS, ModemClient


class TestModemClient:
    @pytest.mark.asyncio
    @patch("netgear_lte2mqtt.modem_client.Modem")
    async def test_login_success(self, mock_modem_cls: MagicMock, mock_config: Config, mock_session: MagicMock) -> None:
        # Verify login passes the configured modem password to eternalegypt
        mock_modem = mock_modem_cls.return_value
        mock_modem.login = AsyncMock()

        client = ModemClient(mock_config, mock_session)
        await client.login()

        mock_modem.login.assert_called_once_with(password=mock_config.MODEM_PASSWORD)

    @pytest.mark.asyncio
    @patch("netgear_lte2mqtt.modem_client.Modem")
    async def test_login_failure(self, mock_modem_cls: MagicMock, mock_config: Config, mock_session: MagicMock) -> None:
        # Verify authentication errors propagate to the caller
        mock_modem = mock_modem_cls.return_value
        mock_modem.login = AsyncMock(side_effect=EternalEgyptError("Auth failed"))

        client = ModemClient(mock_config, mock_session)
        with pytest.raises(EternalEgyptError, match="Auth failed"):
            await client.login()

    @pytest.mark.asyncio
    @patch("netgear_lte2mqtt.modem_client.Modem")
    async def test_get_status_success(
        self, mock_modem_cls: MagicMock, mock_config: Config, mock_session: MagicMock
    ) -> None:
        # Verify status dictionary extraction and general.model fallback
        mock_modem = mock_modem_cls.return_value
        mock_result = MagicMock()
        mock_result.model = None
        mock_result.items = {"general.model": "LB1120", "session.userrole": "Admin"}
        mock_result.serial_number = "SN0000000000"
        mock_result.wire_connected = True
        mock_result.mobile_connected = False
        mock_result.upstream = "Wired"
        mock_result.usage = 1048576
        mock_modem.information = AsyncMock(return_value=mock_result)

        client = ModemClient(mock_config, mock_session)
        status = await client.get_status()

        assert status is not None
        assert set(status.keys()) == set(STATUS_FIELDS)
        assert status["model"] == "LB1120"
        assert status["serial_number"] == "SN0000000000"
        assert status["wire_connected"] is True
        assert status["mobile_connected"] is False
        assert status["upstream"] == "Wired"
        assert status["usage"] == 1048576

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "items",
        [
            {"general.model": "LB1120", "general.fsn": "SN0000000000", "session.userrole": "Admin"},
            {"general.model": "LB1120", "general.fsn": "SN0000000000"},
        ],
    )
    @patch("netgear_lte2mqtt.modem_client.Modem")
    async def test_get_status_non_failover_modem_succeeds_without_relogin(
        self,
        mock_modem_cls: MagicMock,
        mock_config: Config,
        mock_session: MagicMock,
        items: dict[str, str],
    ) -> None:
        # Regression: Verify non-failover modems with wire_connected=None return telemetry without re-login
        mock_modem = mock_modem_cls.return_value
        mock_modem.login = AsyncMock()
        mock_result = MagicMock()
        mock_result.model = None
        mock_result.items = items
        mock_result.serial_number = "SN0000000000"
        mock_result.wire_connected = None
        mock_result.mobile_connected = True
        mock_result.connection_text = "4G"
        mock_modem.information = AsyncMock(return_value=mock_result)

        client = ModemClient(mock_config, mock_session)
        status = await client.get_status()

        assert status is not None
        assert status["model"] == "LB1120"
        assert status["wire_connected"] is None
        assert status["mobile_connected"] is True
        mock_modem.login.assert_not_awaited()
        assert mock_modem.information.call_count == 1

    @pytest.mark.asyncio
    @patch("netgear_lte2mqtt.modem_client.Modem")
    async def test_get_status_wire_disconnected_false_does_not_relogin(
        self, mock_modem_cls: MagicMock, mock_config: Config, mock_session: MagicMock
    ) -> None:
        # Verify wire_connected=False is treated as a valid disconnected WAN state, not an expired session
        mock_modem = mock_modem_cls.return_value
        mock_modem.login = AsyncMock()
        mock_result = MagicMock()
        mock_result.items = {"session.userrole": "Admin", "failover.wanconnected": False}
        mock_result.wire_connected = False
        mock_result.mobile_connected = True
        mock_modem.information = AsyncMock(return_value=mock_result)

        client = ModemClient(mock_config, mock_session)
        status = await client.get_status()

        assert status is not None
        assert status["wire_connected"] is False
        assert status["mobile_connected"] is True
        mock_modem.login.assert_not_awaited()

    @pytest.mark.asyncio
    @patch("netgear_lte2mqtt.modem_client.Modem")
    async def test_get_status_guest_role_triggers_relogin(
        self, mock_modem_cls: MagicMock, mock_config: Config, mock_session: MagicMock
    ) -> None:
        # Regression: Verify Guest session.userrole triggers re-authentication and retry across all models
        mock_modem = mock_modem_cls.return_value
        mock_modem.login = AsyncMock()
        guest_result = MagicMock()
        guest_result.items = {"session.userrole": "Guest", "general.model": "LB1120"}
        guest_result.wire_connected = True
        admin_result = MagicMock()
        admin_result.items = {"session.userrole": "Admin", "general.model": "LB1120"}
        admin_result.wire_connected = None
        admin_result.mobile_connected = True
        mock_modem.information = AsyncMock(side_effect=[guest_result, admin_result])

        client = ModemClient(mock_config, mock_session)
        with patch("netgear_lte2mqtt.modem_client.logger.warning") as mock_log_warning:
            status = await client.get_status()

        assert status is not None
        assert status["mobile_connected"] is True
        mock_log_warning.assert_not_called()
        mock_modem.login.assert_awaited_once_with(password=mock_config.MODEM_PASSWORD)
        assert mock_modem.information.call_count == MAX_STATUS_ATTEMPTS

    @pytest.mark.asyncio
    @patch("netgear_lte2mqtt.modem_client.Modem")
    async def test_get_status_empty_response_triggers_relogin(
        self, mock_modem_cls: MagicMock, mock_config: Config, mock_session: MagicMock
    ) -> None:
        # Verify empty wire_connected response triggers re-authentication and retry
        mock_modem = mock_modem_cls.return_value
        mock_modem.login = AsyncMock()
        expired_result = MagicMock()
        expired_result.wire_connected = None
        valid_result = MagicMock()
        valid_result.wire_connected = True
        mock_modem.information = AsyncMock(side_effect=[expired_result, valid_result])

        client = ModemClient(mock_config, mock_session)
        with patch("netgear_lte2mqtt.modem_client.logger.warning") as mock_log_warning:
            status = await client.get_status()

        assert status is not None
        assert status["wire_connected"] is True
        mock_log_warning.assert_not_called()
        mock_modem.login.assert_awaited_once_with(password=mock_config.MODEM_PASSWORD)
        assert mock_modem.information.call_count == MAX_STATUS_ATTEMPTS

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "expired_payload",
        [
            None,
            MagicMock(items={"failover.enabled": True}, wire_connected=None),
        ],
    )
    @patch("netgear_lte2mqtt.modem_client.Modem")
    async def test_get_status_none_or_failover_missing_wire_connected_triggers_relogin(
        self,
        mock_modem_cls: MagicMock,
        mock_config: Config,
        mock_session: MagicMock,
        expired_payload: MagicMock | None,
    ) -> None:
        # Verify None result or failover items missing wire_connected without session.userrole triggers re-login
        mock_modem = mock_modem_cls.return_value
        mock_modem.login = AsyncMock()
        valid_result = MagicMock()
        valid_result.items = {"failover.wanconnected": True}
        valid_result.wire_connected = True
        mock_modem.information = AsyncMock(side_effect=[expired_payload, valid_result])

        client = ModemClient(mock_config, mock_session)
        status = await client.get_status()

        assert status is not None
        assert status["wire_connected"] is True
        mock_modem.login.assert_awaited_once_with(password=mock_config.MODEM_PASSWORD)
        assert mock_modem.information.call_count == MAX_STATUS_ATTEMPTS

    @pytest.mark.asyncio
    @patch("netgear_lte2mqtt.modem_client.Modem")
    async def test_get_status_still_expired_after_relogin_returns_none(
        self, mock_modem_cls: MagicMock, mock_config: Config, mock_session: MagicMock
    ) -> None:
        # Verify persistent unauthenticated response after re-login returns None
        mock_modem = mock_modem_cls.return_value
        mock_modem.login = AsyncMock()
        expired_result = MagicMock()
        expired_result.items = {"session.userrole": "Guest"}
        expired_result.wire_connected = None
        mock_modem.information = AsyncMock(return_value=expired_result)

        client = ModemClient(mock_config, mock_session)
        status = await client.get_status()

        assert status is None
        mock_modem.login.assert_awaited_once_with(password=mock_config.MODEM_PASSWORD)
        assert mock_modem.information.call_count == MAX_STATUS_ATTEMPTS

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "exc",
        [
            EternalEgyptError("Login Failed"),
            aiohttp.ClientError("Connection reset"),
            TimeoutError("Request timed out"),
            UnicodeDecodeError("utf-8", b"\xff\xfe", 0, 1, "invalid start byte"),
        ],
    )
    @patch("netgear_lte2mqtt.modem_client.Modem")
    async def test_get_status_error_when_relogin_fails(
        self,
        mock_modem_cls: MagicMock,
        mock_config: Config,
        mock_session: MagicMock,
        exc: Exception,
    ) -> None:
        # Regression: Verify operational re-login errors after expired session abort the poll and return None
        mock_modem = mock_modem_cls.return_value
        expired_result = MagicMock()
        expired_result.items = {"session.userrole": "Guest"}
        expired_result.wire_connected = None
        mock_modem.information = AsyncMock(return_value=expired_result)
        mock_modem.login = AsyncMock(side_effect=exc)

        client = ModemClient(mock_config, mock_session)
        status = await client.get_status()

        assert status is None
        mock_modem.login.assert_awaited_once_with(password=mock_config.MODEM_PASSWORD)
        assert mock_modem.information.call_count == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "exc",
        [
            EternalEgyptError("Autologin failed"),
            aiohttp.ClientError("Connection reset"),
            TimeoutError("Request timed out"),
            UnicodeDecodeError("utf-8", b"\xff\xfe", 0, 1, "invalid start byte"),
        ],
    )
    @patch("netgear_lte2mqtt.modem_client.Modem")
    async def test_get_status_modem_error_returns_none_without_redundant_relogin(
        self,
        mock_modem_cls: MagicMock,
        mock_config: Config,
        mock_session: MagicMock,
        exc: Exception,
    ) -> None:
        # Regression: Verify expected modem/network errors return None without redundant re-login
        mock_modem = mock_modem_cls.return_value
        mock_modem.login = AsyncMock()
        mock_modem.information = AsyncMock(side_effect=exc)

        client = ModemClient(mock_config, mock_session)
        status = await client.get_status()

        assert status is None
        mock_modem.login.assert_not_awaited()
        assert mock_modem.information.call_count == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "exc",
        [
            TypeError("unexpected bug"),
            ValueError("unexpected value bug"),
        ],
    )
    @patch("netgear_lte2mqtt.modem_client.Modem")
    async def test_get_status_propagates_unexpected_programming_error(
        self,
        mock_modem_cls: MagicMock,
        mock_config: Config,
        mock_session: MagicMock,
        exc: Exception,
    ) -> None:
        # Regression: Verify unexpected programming errors (including generic ValueError) are not swallowed
        mock_modem = mock_modem_cls.return_value
        mock_modem.login = AsyncMock()
        mock_modem.information = AsyncMock(side_effect=exc)

        client = ModemClient(mock_config, mock_session)
        with pytest.raises(type(exc), match=str(exc)):
            await client.get_status()

        mock_modem.login.assert_not_awaited()
