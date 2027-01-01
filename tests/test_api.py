"""Tests for the Norges Bank SDMX parser."""

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.norges_bank import api as api_module
from custom_components.norges_bank.api import (
    NorgesBankApi,
    NorgesBankResponseError,
    _latest_observation,
    _resolve_attributes,
    _validate_json_limits,
)
from custom_components.norges_bank.const import METADATA_URL


def _series_dimensions() -> list[dict]:
    return [
        {"id": "FREQ", "values": [{"id": "B"}]},
        {
            "id": "BASE_CUR",
            "values": [
                {"id": "EUR", "name": "Euro"},
                {"id": "SEK", "name": "Svenske kroner"},
            ],
        },
        {"id": "QUOTE_CUR", "values": [{"id": "NOK"}]},
        {"id": "TENOR", "values": [{"id": "SP"}]},
    ]


async def test_get_json_reads_bounded_response() -> None:
    """A response within the byte budget should retain ordinary JSON behavior."""
    body = b'{"data": {}}'
    response = MagicMock()
    response.headers = {}
    response.content_length = len(body)
    response.content.read = AsyncMock(side_effect=[body, b""])
    session = MagicMock()
    session.get.return_value.__aenter__.return_value = response

    result = await NorgesBankApi(session)._get_json(METADATA_URL)

    assert result == {"data": {}}
    session.get.assert_called_once_with(
        METADATA_URL,
        timeout=20,
        headers={"Accept-Encoding": "identity"},
        auto_decompress=False,
        allow_redirects=False,
    )


async def test_get_json_rejects_declared_oversize() -> None:
    """An excessive Content-Length should be rejected before any body read."""
    response = MagicMock()
    response.headers = {}
    response.content_length = api_module.MAX_RESPONSE_BYTES + 1
    response.content.read = AsyncMock()
    session = MagicMock()
    session.get.return_value.__aenter__.return_value = response

    with pytest.raises(NorgesBankResponseError, match="exceeds limit"):
        await NorgesBankApi(session)._get_json("https://example.test")

    response.content.read.assert_not_awaited()


async def test_get_json_rejects_compressed_response() -> None:
    """Unexpected compression cannot expand before the received-byte check."""
    response = MagicMock()
    response.headers = {"Content-Encoding": "gzip"}
    response.content_length = 100
    response.content.read = AsyncMock()
    session = MagicMock()
    session.get.return_value.__aenter__.return_value = response

    with pytest.raises(NorgesBankResponseError, match="compressed response"):
        await NorgesBankApi(session)._get_json("https://example.test")

    response.content.read.assert_not_awaited()


async def test_get_json_rejects_streamed_oversize() -> None:
    """A chunked body should stop once received bytes exceed budget."""
    response = MagicMock()
    response.headers = {}
    response.content_length = None
    response.content.read = AsyncMock(side_effect=[b"12345678", b"9"])
    session = MagicMock()
    session.get.return_value.__aenter__.return_value = response

    with (
        patch.object(api_module, "MAX_RESPONSE_BYTES", 8),
        pytest.raises(NorgesBankResponseError, match="exceeds limit"),
    ):
        await NorgesBankApi(session)._get_json("https://example.test")

    assert response.content.read.await_count == 2


def test_json_limits_reject_excessive_nesting() -> None:
    """Decoded JSON nesting should be constrained before SDMX traversal."""
    with (
        patch.object(api_module, "MAX_JSON_DEPTH", 1),
        pytest.raises(NorgesBankResponseError, match="nesting exceeds"),
    ):
        _validate_json_limits({"outer": {"inner": 1}})


def _currency_metadata(unit_multiplier: object) -> dict:
    return {
        "data": {
            "structure": {
                "dimensions": {"series": _series_dimensions()},
                "attributes": {
                    "series": [
                        {"id": "DECIMALS", "values": [{"id": "4"}]},
                        {"id": "UNIT_MULT", "values": [{"id": unit_multiplier}]},
                    ]
                },
            },
            "dataSets": [{"series": {"0:1:0:0": {"attributes": [0, 0]}}}],
        }
    }


async def test_get_latest_rates_parses_captured_response() -> None:
    """Parse the structure returned by the live Norges Bank endpoint."""
    fixture = Path(__file__).parent / "fixtures" / "latest_rates.json"
    api = NorgesBankApi(MagicMock())
    api._get_json = AsyncMock(return_value=json.loads(fixture.read_text("utf-8")))

    result = await api.async_get_latest_rates(["USD", "DKK", "SEK", "GBP", "EUR"])

    assert {code: rate.value for code, rate in result.items()} == {
        "DKK": 145.52,
        "USD": 9.3405,
        "GBP": 12.686,
        "EUR": 10.877,
        "SEK": 98.14,
    }
    assert result["DKK"].currency.base_amount == 100
    assert result["SEK"].currency.base_amount == 100
    assert result["USD"].currency.base_amount == 1
    assert result["DKK"].currency.decimal_places == 2
    assert result["USD"].currency.decimal_places == 4
    assert {rate.observation_date for rate in result.values()} == {"2026-08-27"}


async def test_get_policy_rate_selects_sd_series() -> None:
    """The policy-rate parser should select SD, not the related OL or RR rates."""
    fixture = Path(__file__).parent / "fixtures" / "policy_rate.json"
    api = NorgesBankApi(MagicMock())
    api._get_json = AsyncMock(return_value=json.loads(fixture.read_text("utf-8")))

    result = await api.async_get_policy_rate()

    assert result.value == 4.25
    assert result.observation_date == "2026-08-26"
    assert result.decimal_places == 2


async def test_get_latest_rates_uses_combined_request_and_latest_valid_value(
    currencies: dict,
) -> None:
    """The parser should keep quotations and skip a null newest observation."""
    api = NorgesBankApi(MagicMock())
    api._get_json = AsyncMock(
        return_value={
            "data": {
                "structure": {
                    "dimensions": {
                        "series": _series_dimensions(),
                        "observation": [
                            {
                                "id": "TIME_PERIOD",
                                "values": [
                                    {"id": "2026-08-26"},
                                    {"id": "2026-08-27"},
                                    {"id": "2026-08-28"},
                                ],
                            }
                        ],
                    },
                    "attributes": {"series": []},
                },
                "dataSets": [
                    {
                        "series": {
                            "0:0:0:0": {"observations": {"0": [11.7], "2": [None]}},
                            "0:1:0:0": {"observations": {"1": [105.2]}},
                        }
                    }
                ],
            }
        }
    )

    result = await api.async_get_latest_rates(["SEK", "EUR", "EUR"], currencies)

    assert result["EUR"].value == 11.7
    assert result["EUR"].observation_date == "2026-08-26"
    assert result["SEK"].value == 105.2
    url = api._get_json.await_args.args[0]
    assert "/B.EUR+SEK.NOK.SP" in url


async def test_get_latest_rates_rejects_unrequested_currency(
    currencies: dict,
) -> None:
    """A response cannot add a currency outside the bounded requested set."""
    api = NorgesBankApi(MagicMock())
    api._get_json = AsyncMock(
        return_value={
            "data": {
                "structure": {
                    "dimensions": {
                        "series": _series_dimensions(),
                        "observation": [
                            {
                                "id": "TIME_PERIOD",
                                "values": [{"id": "2026-08-27"}],
                            }
                        ],
                    },
                    "attributes": {"series": []},
                },
                "dataSets": [{"series": {"0:1:0:0": {"observations": {"0": [105.2]}}}}],
            }
        }
    )

    with pytest.raises(NorgesBankResponseError, match="unrequested currency SEK"):
        await api.async_get_latest_rates(["EUR"], currencies)


@pytest.mark.parametrize(
    ("unit_multiplier", "base_amount"),
    [("0", 1), ("2", 100)],
)
async def test_get_currencies_resolves_unit_multiplier(
    unit_multiplier: str, base_amount: int
) -> None:
    """Metadata attributes should define the published base amount."""
    api = NorgesBankApi(MagicMock())
    api._get_json = AsyncMock(return_value=_currency_metadata(unit_multiplier))

    result = await api.async_get_currencies()

    assert result["SEK"].base_amount == base_amount
    assert result["SEK"].decimal_places == 4


async def test_get_currencies_accepts_import_weighted_index() -> None:
    """Norges Bank publishes I44 alongside the three-letter currency codes."""
    payload = _currency_metadata("0")
    dimensions = payload["data"]["structure"]["dimensions"]["series"]
    base_currency = next(item for item in dimensions if item["id"] == "BASE_CUR")
    base_currency["values"][1]["id"] = "I44"
    api = NorgesBankApi(MagicMock())
    api._get_json = AsyncMock(return_value=payload)

    result = await api.async_get_currencies()

    assert result["I44"].code == "I44"


@pytest.mark.parametrize(
    "currency_code",
    ["[Review](https://example.invalid)", "sek", "SE1", "I45", "ＳＥＫ"],
)
async def test_get_currencies_rejects_invalid_currency_code(
    currency_code: str,
) -> None:
    """Metadata cannot expose nonstandard currency identifiers for selection."""
    payload = _currency_metadata("0")
    dimensions = payload["data"]["structure"]["dimensions"]["series"]
    base_currency = next(item for item in dimensions if item["id"] == "BASE_CUR")
    base_currency["values"][1]["id"] = currency_code
    api = NorgesBankApi(MagicMock())
    api._get_json = AsyncMock(return_value=payload)

    with pytest.raises(NorgesBankResponseError, match="currency code"):
        await api.async_get_currencies()


@pytest.mark.parametrize(
    "unit_multiplier",
    ["-1", "1", "3", "10000000000", True, 2.5],
)
async def test_get_currencies_rejects_unsupported_unit_multiplier(
    unit_multiplier: object,
) -> None:
    """Unsupported multipliers should fail before constructing currency metadata."""
    api = NorgesBankApi(MagicMock())
    api._get_json = AsyncMock(return_value=_currency_metadata(unit_multiplier))

    with pytest.raises(NorgesBankResponseError, match="UNIT_MULT"):
        await api.async_get_currencies()


async def test_get_latest_rates_rejects_unsupported_unit_multiplier() -> None:
    """The rate parser fallback should enforce the same multiplier boundary."""
    fixture = Path(__file__).parent / "fixtures" / "latest_rates.json"
    payload = json.loads(fixture.read_text("utf-8"))
    attributes = payload["data"]["structure"]["attributes"]["series"]
    attributes[2]["values"][0]["id"] = "10000000000"
    api = NorgesBankApi(MagicMock())
    api._get_json = AsyncMock(return_value=payload)

    with pytest.raises(NorgesBankResponseError, match="UNIT_MULT"):
        await api.async_get_latest_rates(["DKK"])


async def test_get_currencies_rejects_invalid_response() -> None:
    """Invalid metadata should raise a domain-specific response error."""
    api = NorgesBankApi(MagicMock())
    api._get_json = AsyncMock(return_value={"data": {}})

    with pytest.raises(NorgesBankResponseError):
        await api.async_get_currencies()


def test_resolve_attributes_ignores_invalid_indexes() -> None:
    """Malformed optional attributes should not break the response."""
    definitions = [{"id": "UNIT_MULT", "values": [{"id": "2"}]}]
    assert _resolve_attributes(definitions, [99]) == {}


@pytest.mark.parametrize("invalid_value", ["invalid", "NaN", "Infinity", None])
def test_latest_observation_skips_invalid_values(invalid_value) -> None:
    """An invalid newest value must not hide an older valid quotation."""
    assert _latest_observation(
        {"0": [11.7], "1": [invalid_value], "99": [99], "-1": [99]},
        [{"id": "2026-08-26"}, {"id": "2026-08-27"}],
    ) == (11.7, "2026-08-26")


def test_latest_observation_uses_date_order() -> None:
    """SDMX indexes describe positions, not chronological order."""
    assert _latest_observation(
        {"0": [11.8], "1": [11.7]},
        [{"id": "2026-08-27"}, {"id": "2026-08-26"}],
    ) == (11.8, "2026-08-27")


def test_latest_observation_rejects_excessive_cardinality() -> None:
    """Reject attacker-sized observation series instead of truncating them."""
    with (
        patch.object(api_module, "MAX_OBSERVATIONS_PER_SERIES", 1),
        pytest.raises(NorgesBankResponseError, match="per series"),
    ):
        _latest_observation(
            {"0": [11.8], "1": [11.7]},
            [{"id": "2026-08-27"}, {"id": "2026-08-26"}],
        )
