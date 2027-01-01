"""Tests for Norges Bank config-entry setup."""

from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryNotReady
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.norges_bank import async_setup_entry
from custom_components.norges_bank.api import NorgesBankConnectionError
from custom_components.norges_bank.const import (
    CONF_CURRENCIES,
    CONF_INCLUDE_POLICY_RATE,
    DOMAIN,
)


async def test_reload_removes_only_deselected_sensors(
    hass: HomeAssistant, mock_api: AsyncMock
) -> None:
    """Keep selected sensors and unrelated entries when options change."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_CURRENCIES: ["EUR", "SEK"], CONF_INCLUDE_POLICY_RATE: True},
    )
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    eur = registry.async_get_entity_id("sensor", DOMAIN, "norges_bank_eur")
    assert eur
    for key in ("norges_bank_sek", "norges_bank_policy_rate"):
        assert registry.async_get_entity_id("sensor", DOMAIN, key)

    # Add the unrelated entry after startup so HA does not auto-load it.
    other = MockConfigEntry(domain=DOMAIN, data={CONF_CURRENCIES: ["USD"]})
    other.add_to_hass(hass)
    unrelated = registry.async_get_or_create(
        "sensor", DOMAIN, "norges_bank_usd", config_entry=other
    )
    hass.config_entries.async_update_entry(
        entry, options={CONF_CURRENCIES: ["EUR"], CONF_INCLUDE_POLICY_RATE: False}
    )
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert registry.async_get(eur) is not None
    assert registry.async_get(unrelated.entity_id) is not None
    for key in ("norges_bank_sek", "norges_bank_policy_rate"):
        assert registry.async_get_entity_id("sensor", DOMAIN, key) is None


async def test_setup_entry(
    hass: HomeAssistant, mock_api: AsyncMock, rates: dict
) -> None:
    """Setup fetches metadata and performs the first coordinated refresh."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_CURRENCIES: ["EUR"]})
    entry.add_to_hass(hass)

    with patch.object(hass.config_entries, "async_forward_entry_setups") as forward:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.runtime_data.data == rates
    forward.assert_awaited_once()


async def test_setup_entry_retries_metadata_failure(hass: HomeAssistant) -> None:
    """Temporary metadata failures should enter Home Assistant's retry flow."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_CURRENCIES: ["EUR"]})

    with (
        patch(
            "custom_components.norges_bank.NorgesBankApi.async_get_currencies",
            side_effect=NorgesBankConnectionError("offline"),
        ),
        pytest.raises(ConfigEntryNotReady),
    ):
        await async_setup_entry(hass, entry)


async def test_setup_entry_creates_issue_for_removed_currency(
    hass: HomeAssistant, mock_api: AsyncMock
) -> None:
    """A selected currency missing from metadata should create a repair issue."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_CURRENCIES: ["EUR", "JPY"]})
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    jpy = registry.async_get_or_create(
        "sensor", DOMAIN, "norges_bank_jpy", config_entry=entry
    )

    with (
        patch("custom_components.norges_bank.ir.async_create_issue") as create_issue,
        patch.object(hass.config_entries, "async_forward_entry_setups"),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.runtime_data.selected_currencies == ["EUR"]
    assert registry.async_get(jpy.entity_id) is not None
    create_issue.assert_called_once()
    assert create_issue.call_args.kwargs["translation_placeholders"] == {
        "currencies": "JPY"
    }


async def test_setup_entry_escapes_removed_currency_markdown(
    hass: HomeAssistant, mock_api: AsyncMock
) -> None:
    """Legacy currency values should remain literal text in repair issues."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_CURRENCIES: ["EUR", "[Review](https://attacker.example)"],
        },
    )
    entry.add_to_hass(hass)

    with (
        patch("custom_components.norges_bank.ir.async_create_issue") as create_issue,
        patch.object(hass.config_entries, "async_forward_entry_setups"),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert create_issue.call_args.kwargs["translation_placeholders"] == {
        "currencies": (
            "&#91;Review&#93;&#40;https&#58;&#47;&#47;"
            "attacker&#46;example&#41;"
        )
    }


async def test_setup_entry_clears_removed_currency_issue(
    hass: HomeAssistant, mock_api: AsyncMock
) -> None:
    """Setup should clear an obsolete removed-currency issue."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_CURRENCIES: ["EUR"]})
    entry.add_to_hass(hass)

    with (
        patch("custom_components.norges_bank.ir.async_delete_issue") as delete_issue,
        patch.object(hass.config_entries, "async_forward_entry_setups"),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    delete_issue.assert_called_once_with(hass, DOMAIN, "removed_currencies")
