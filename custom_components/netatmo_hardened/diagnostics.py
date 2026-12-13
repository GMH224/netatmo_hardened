"""Diagnostics support for Netatmo."""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from .const import CONF_WEATHER_AREAS
from .coordinator import ACCOUNT, NetatmoConfigEntry
from .helper import pseudonymise_identifiers

TO_REDACT = {
    "access_token",
    "refresh_token",
    "restricted_access_token",
    "restricted_refresh_token",
    "webhook_id",
    "cloudhook_url",
    "lat_ne",
    "lat_sw",
    "lon_ne",
    "lon_sw",
    "coordinates",
    "name",
    "timetable",
    "zones",
    "pseudo",
    "url",
    # [hardened-fork] R-09. Location and account details. Home Assistant's
    # redaction only matched coordinates, so a home's city, country, altitude
    # and time zone - and the account e-mail - still reached a public issue.
    "place",
    "city",
    "country",
    "altitude",
    "timezone",
    "location",
    "address",
    "street",
    "postal_code",
    "email",
    "mail",
    CONF_WEATHER_AREAS,
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, config_entry: NetatmoConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    data_handler = config_entry.runtime_data

    # [hardened-fork] R-09. Identifiers are pseudonymised across the whole
    # document rather than blanked, so a report still shows which module is
    # bridged by which station without revealing either id.
    return pseudonymise_identifiers(
        {
            "info": async_redact_data(
                {
                    **config_entry.as_dict(),
                    "webhook_registered": data_handler.webhook,
                },
                TO_REDACT,
            ),
            "data": {
                ACCOUNT: async_redact_data(
                    data_handler.account.raw_data,
                    TO_REDACT,
                )
            },
        }
    )
