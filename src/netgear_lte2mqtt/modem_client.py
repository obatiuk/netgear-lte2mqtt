import logging
from collections.abc import Mapping
from typing import Any, Final

import aiohttp
from eternalegypt import Error as EternalEgyptError
from eternalegypt import Modem

from netgear_lte2mqtt.config import Config

logger = logging.getLogger(__name__)

MAX_STATUS_ATTEMPTS: Final = 2
NON_FAILOVER_REQUIRED_FIELDS: Final = ("serial_number", "connection_text", "radio_quality")
# eternalegypt decodes modem HTTP bodies via aiohttp response.text() without catching malformed bytes
MODEM_OPERATIONAL_ERRORS: Final = (EternalEgyptError, aiohttp.ClientError, TimeoutError, UnicodeDecodeError)

STATUS_FIELDS: Final = (
    "model",
    "serial_number",
    "wire_connected",
    "mobile_connected",
    "upstream",
    "connection_text",
    "connection_type",
    "current_nw_service_type",
    "current_ps_service_type",
    "register_network_display",
    "roaming",
    "radio_quality",
    "rx_level",
    "tx_level",
    "current_band",
    "cell_id",
    "usage",
)


class ModemClient:
    """Client for interacting with the Netgear modem."""

    __slots__ = ("_config", "_modem")

    def __init__(self, config: Config, session: aiohttp.ClientSession) -> None:
        """Initializes the modem client with the shared HTTP session."""
        self._config = config
        self._modem = Modem(hostname=config.MODEM_HOST, websession=session)  # pyright: ignore[reportCallIssue]

    async def login(self) -> None:
        """Performs authentication with the modem."""
        logger.debug("Authenticating with modem at %s...", self._config.MODEM_HOST)
        try:
            await self._modem.login(password=self._config.MODEM_PASSWORD)
            logger.info("Successfully logged into modem at %s", self._config.MODEM_HOST)
        except Exception as e:
            logger.error("Failed to log into modem at %s: %s", self._config.MODEM_HOST, e)
            raise

    async def get_status(self) -> dict[str, Any] | None:
        """
        Retrieves the current status attributes from the modem.
        Re-authenticates once if the modem web session has expired.
        Returns a dictionary of modem status fields, or None if an operational error occurs.
        """
        for attempt in range(MAX_STATUS_ATTEMPTS):
            logger.debug(
                "Polling modem at %s (attempt %d/%d)...",
                self._config.MODEM_HOST,
                attempt + 1,
                MAX_STATUS_ATTEMPTS,
            )
            try:
                result = await self._modem.information()
            except MODEM_OPERATIONAL_ERRORS as e:
                logger.error("Error retrieving modem status: %s", e)
                return None

            # eternalegypt can return unauthenticated/empty fields without raising when the web session expires
            if _is_session_expired(result):
                if attempt < MAX_STATUS_ATTEMPTS - 1:
                    logger.debug("Modem session expired; attempting re-login...")
                    try:
                        await self.login()
                    except MODEM_OPERATIONAL_ERRORS:
                        logger.error("Re-login attempt failed; aborting current status poll")
                        return None
                    continue
                logger.error("Modem returned unauthenticated or empty status after re-login")
                break

            status = {field: getattr(result, field, None) for field in STATUS_FIELDS}
            # Fall back to the raw general.model item when the top-level attribute is unpopulated
            items = getattr(result, "items", None)
            if status["model"] is None and isinstance(items, Mapping):
                status["model"] = items.get("general.model")

            logger.debug(
                "Modem poll succeeded: model=%s, serial_number=%s, upstream=%s, wire_connected=%s, mobile_connected=%s",
                status.get("model"),
                status.get("serial_number"),
                status.get("upstream"),
                status.get("wire_connected"),
                status.get("mobile_connected"),
            )
            return status
        return None


def _is_session_expired(result: Any) -> bool:
    """Returns True when eternalegypt returns an unauthenticated or empty modem status."""
    if result is None:
        return True

    items = getattr(result, "items", None)
    if isinstance(items, Mapping) and items:
        user_role = items.get("session.userrole")
        if isinstance(user_role, str):
            return user_role.lower() != "admin"
        if any(isinstance(key, str) and key.startswith("failover.") for key in items):
            return getattr(result, "wire_connected", None) is None
        return not any(getattr(result, field, None) not in (None, "") for field in NON_FAILOVER_REQUIRED_FIELDS)

    return getattr(result, "wire_connected", None) is None
