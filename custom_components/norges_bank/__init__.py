"""Norges Bank integration."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry, ConfigEntryNotReady
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import NorgesBankApi, NorgesBankApiError
from .const import CONF_CURRENCIES, DEFAULT_CURRENCIES, DOMAIN
from .coordinator import NorgesBankCoordinator

PLATFORMS = [Platform.SENSOR]

type NorgesBankConfigEntry = ConfigEntry[NorgesBankCoordinator]


def _escape_markdown(value: str) -> str:
    """Encode a dynamic value so Markdown renders it as literal text."""
    return "".join(
        character if character.isalnum() else f"&#{ord(character)};"
        for character in value
    )


async def async_setup_entry(
    hass: HomeAssistant,
    entry: NorgesBankConfigEntry,
) -> bool:
    """Set up Norges Bank from a config entry."""
    api = NorgesBankApi(async_get_clientsession(hass))
    try:
        currencies = await api.async_get_currencies()
    except NorgesBankApiError as err:
        raise ConfigEntryNotReady(
            f"Error communicating with Norges Bank: {err}"
        ) from err

    configured = entry.options.get(
        CONF_CURRENCIES,
        entry.data.get(CONF_CURRENCIES, DEFAULT_CURRENCIES),
    )
    missing = sorted(set(configured) - currencies.keys())
    if missing:
        ir.async_create_issue(
            hass,
            DOMAIN,
            "removed_currencies",
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key="removed_currencies",
            translation_placeholders={
                "currencies": ", ".join(_escape_markdown(code) for code in missing)
            },
        )
    else:
        ir.async_delete_issue(hass, DOMAIN, "removed_currencies")

    coordinator = NorgesBankCoordinator(hass, entry, api, currencies)
    await coordinator.async_config_entry_first_refresh()

    # Keep configured currencies even when missing from the API metadata.
    selected_ids = {f"{DOMAIN}_{code.lower()}" for code in configured}
    if coordinator.include_policy_rate:
        selected_ids.add(f"{DOMAIN}_policy_rate")
    registry = er.async_get(hass)
    for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
        if (
            entity.platform == DOMAIN
            and entity.domain == Platform.SENSOR
            and entity.unique_id not in selected_ids
        ):
            registry.async_remove(entity.entity_id)

    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(
    hass: HomeAssistant,
    entry: NorgesBankConfigEntry,
) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
