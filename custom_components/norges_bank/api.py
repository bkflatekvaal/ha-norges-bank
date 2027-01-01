"""Norges Bank SDMX-JSON API client."""

from __future__ import annotations

import json
import logging
import math
import re
from datetime import date, timedelta
from typing import Any

from aiohttp import ClientError, ClientSession

from .const import (
    API_BASE,
    FREQUENCY,
    METADATA_URL,
    POLICY_RATE_URL,
    QUOTE_CURRENCY,
    TENOR,
)
from .models import CurrencyInfo, ExchangeRate, PolicyRate

_LOGGER = logging.getLogger(__name__)

MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_JSON_DEPTH = 20
MAX_JSON_ITEMS = 50_000
MAX_STRING_LENGTH = 4_096
MAX_DIMENSIONS = 16
MAX_VALUES_PER_DIMENSION = 256
MAX_SERIES = 256
MAX_ATTRIBUTES = 32
MAX_ATTRIBUTE_VALUES = 256
MAX_TOTAL_ATTRIBUTE_VALUES = 1_024
MAX_OBSERVATIONS_PER_SERIES = 64
MAX_TOTAL_OBSERVATIONS = 4_096
MAX_OBSERVATION_FIELDS = MAX_ATTRIBUTES + 1
MAX_CURRENCIES = 128
MAX_RESULTS = MAX_CURRENCIES

_READ_CHUNK_BYTES = 64 * 1024
_MAX_DATASETS = 1
_MAX_ATTRIBUTE_GROUPS = 8
_MAX_SERIES_FIELDS = 16
_SUPPORTED_UNIT_MULTIPLIERS = frozenset({0, 2})
_CURRENCY_CODE_PATTERN = re.compile(r"[A-Z]{3}")


class NorgesBankApiError(Exception):
    """Base API error."""


class NorgesBankConnectionError(NorgesBankApiError):
    """Connection error."""


class NorgesBankResponseError(NorgesBankApiError):
    """Unexpected API response."""


class NorgesBankApi:
    """Small client for Norges Bank's SDMX-JSON exchange-rate API."""

    def __init__(self, session: ClientSession) -> None:
        self._session = session

    async def async_get_currencies(self) -> dict[str, CurrencyInfo]:
        """Return available business-day spot currencies quoted in NOK."""
        payload = await self._get_json(METADATA_URL)

        try:
            data = payload["data"]
            structure = data["structure"]
            datasets = _bounded_list(
                data["dataSets"], "metadata data sets", _MAX_DATASETS
            )
            dataset = _bounded_dict(datasets[0], "metadata data set")
            dimensions = structure["dimensions"]["series"]
            series = _bounded_dict(dataset["series"], "metadata series", MAX_SERIES)
        except (KeyError, IndexError, TypeError) as err:
            raise NorgesBankResponseError("Invalid metadata response") from err

        dim_ids, dim_values = _parse_dimensions(dimensions, "metadata")
        attribute_definitions = _series_attribute_definitions(structure, "metadata")
        _validate_series_entries(
            series,
            "metadata",
            include_observations=False,
        )

        required = {"FREQ", "BASE_CUR", "QUOTE_CUR", "TENOR"}
        if not required.issubset(dim_ids):
            raise NorgesBankResponseError("Required EXR dimensions are missing")

        currencies: dict[str, CurrencyInfo] = {}

        for series_key, series_data in series.items():
            series_data = _bounded_dict(
                series_data, "metadata series data", _MAX_SERIES_FIELDS
            )
            key_parts = series_key.split(":")
            if len(key_parts) != len(dim_ids):
                continue

            selected: dict[str, dict[str, Any]] = {}
            invalid = False
            for dim_id, raw_index in zip(dim_ids, key_parts, strict=True):
                try:
                    selected[dim_id] = dim_values[dim_id][int(raw_index)]
                except (ValueError, IndexError):
                    invalid = True
                    break
            if invalid:
                continue

            if (
                selected["FREQ"]["id"] != FREQUENCY
                or selected["QUOTE_CUR"]["id"] != QUOTE_CURRENCY
                or selected["TENOR"]["id"] != TENOR
            ):
                continue

            base = selected["BASE_CUR"]
            code = _currency_code(base.get("id"), "metadata currency code")
            name = _optional_string(base.get("name"), code, "metadata currency name")

            if code not in currencies and len(currencies) >= MAX_CURRENCIES:
                raise NorgesBankResponseError(
                    f"metadata currencies exceeds limit of {MAX_CURRENCIES}"
                )

            # The metadata response contains UNIT_MULT as a series attribute.
            # Resolve it generically instead of relying on a fixed attribute index.
            attributes = _resolve_attributes(
                attribute_definitions,
                _bounded_list(
                    series_data.get("attributes", []),
                    "metadata series attributes",
                    MAX_ATTRIBUTES,
                ),
            )
            unit_multiplier = _parse_unit_multiplier(
                attributes.get("UNIT_MULT", {}).get("id")
            )
            decimal_places = _optional_int(attributes.get("DECIMALS", {}).get("id"))

            currencies[code] = CurrencyInfo(
                code=code,
                name=name,
                unit_multiplier=unit_multiplier,
                decimal_places=decimal_places,
            )

        if not currencies:
            raise NorgesBankResponseError("No NOK spot currencies found in metadata")

        return dict(sorted(currencies.items()))

    async def async_get_latest_rates(
        self,
        currencies: list[str],
        currency_info: dict[str, CurrencyInfo] | None = None,
    ) -> dict[str, ExchangeRate]:
        """Fetch the latest available rate for each selected currency."""
        if not currencies:
            return {}

        requested_codes: set[str] = set()
        for code in currencies:
            requested_codes.add(_required_string(code, "requested currency code"))
            if len(requested_codes) > MAX_CURRENCIES:
                raise NorgesBankResponseError(
                    f"requested currencies exceeds limit of {MAX_CURRENCIES}"
                )

        # A 14-day lookback safely spans weekends and ordinary holiday periods.
        end_period = date.today()
        start_period = end_period - timedelta(days=14)

        codes = "+".join(sorted(requested_codes))
        url = (
            f"{API_BASE}/{FREQUENCY}.{codes}.{QUOTE_CURRENCY}.{TENOR}"
            "?format=sdmx-json"
            f"&startPeriod={start_period.isoformat()}"
            f"&endPeriod={end_period.isoformat()}"
            "&locale=no"
        )
        payload = await self._get_json(url)

        try:
            data = payload["data"]
            structure = data["structure"]
            datasets = _bounded_list(
                data["dataSets"], "exchange-rate data sets", _MAX_DATASETS
            )
            dataset = _bounded_dict(datasets[0], "exchange-rate data set")
            dimensions = structure["dimensions"]
            series_dimensions = _bounded_list(
                dimensions["series"], "exchange-rate series dimensions", MAX_DIMENSIONS
            )
            observation_dimensions = _bounded_list(
                dimensions["observation"],
                "exchange-rate observation dimensions",
                MAX_DIMENSIONS,
            )
            series = _bounded_dict(
                dataset["series"], "exchange-rate series", MAX_SERIES
            )
        except (KeyError, IndexError, TypeError) as err:
            raise NorgesBankResponseError("Invalid exchange-rate response") from err

        if len(series_dimensions) + len(observation_dimensions) > MAX_DIMENSIONS:
            raise NorgesBankResponseError(
                f"exchange-rate dimensions exceeds limit of {MAX_DIMENSIONS}"
            )

        series_dim_ids, series_dim_values = _parse_dimensions(
            series_dimensions, "exchange-rate series"
        )
        _parse_dimensions(observation_dimensions, "exchange-rate observation")
        attribute_definitions = _series_attribute_definitions(
            structure, "exchange-rate"
        )
        _validate_series_entries(
            series,
            "exchange-rate",
            include_observations=True,
        )

        time_dimension = next(
            (
                dimension
                for dimension in observation_dimensions
                if dimension.get("id") == "TIME_PERIOD"
            ),
            None,
        )
        if time_dimension is None:
            raise NorgesBankResponseError("TIME_PERIOD dimension is missing")

        time_values = time_dimension.get("values", [])
        result: dict[str, ExchangeRate] = {}

        for series_key, series_data in series.items():
            series_data = _bounded_dict(
                series_data, "exchange-rate series data", _MAX_SERIES_FIELDS
            )
            observations = _bounded_dict(
                series_data.get("observations", {}),
                "exchange-rate observations",
                MAX_OBSERVATIONS_PER_SERIES,
            )

            key_parts = series_key.split(":")
            if len(key_parts) != len(series_dim_ids):
                continue

            selected: dict[str, dict[str, Any]] = {}
            invalid = False
            for dim_id, raw_index in zip(series_dim_ids, key_parts, strict=True):
                try:
                    selected[dim_id] = series_dim_values[dim_id][int(raw_index)]
                except (ValueError, IndexError):
                    invalid = True
                    break
            if invalid:
                continue

            base = selected.get("BASE_CUR")
            if not base:
                continue

            code = _required_string(base.get("id"), "exchange-rate currency code")
            if code not in requested_codes:
                raise NorgesBankResponseError(
                    f"Exchange-rate response included unrequested currency {code}"
                )
            if not observations:
                continue

            latest = _latest_observation(observations, time_values)
            if latest is None:
                continue
            value, observation_date = latest

            info = None if currency_info is None else currency_info.get(code)
            if info is None:
                attrs = _resolve_attributes(
                    attribute_definitions,
                    _bounded_list(
                        series_data.get("attributes", []),
                        "exchange-rate series attributes",
                        MAX_ATTRIBUTES,
                    ),
                )
                unit_multiplier = _parse_unit_multiplier(
                    attrs.get("UNIT_MULT", {}).get("id")
                )
                decimal_places = _optional_int(attrs.get("DECIMALS", {}).get("id"))
                info = CurrencyInfo(
                    code=code,
                    name=_optional_string(
                        base.get("name"), code, "exchange-rate currency name"
                    ),
                    unit_multiplier=unit_multiplier,
                    decimal_places=decimal_places,
                )

            if code not in result and len(result) >= MAX_RESULTS:
                raise NorgesBankResponseError(
                    f"exchange-rate results exceeds limit of {MAX_RESULTS}"
                )
            result[code] = ExchangeRate(
                currency=info,
                value=value,
                observation_date=observation_date,
            )

        return result

    async def async_get_policy_rate(self) -> PolicyRate:
        """Fetch the latest policy-rate observation."""
        payload = await self._get_json(POLICY_RATE_URL)

        try:
            data = payload["data"]
            structure = data["structure"]
            datasets = _bounded_list(
                data["dataSets"], "policy-rate data sets", _MAX_DATASETS
            )
            dataset = _bounded_dict(datasets[0], "policy-rate data set")
            dimensions = structure["dimensions"]
            series_dimensions = _bounded_list(
                dimensions["series"], "policy-rate series dimensions", MAX_DIMENSIONS
            )
            observation_dimensions = _bounded_list(
                dimensions["observation"],
                "policy-rate observation dimensions",
                MAX_DIMENSIONS,
            )
            series = _bounded_dict(dataset["series"], "policy-rate series", MAX_SERIES)
        except (KeyError, IndexError, TypeError) as err:
            raise NorgesBankResponseError("Invalid policy-rate response") from err

        if len(series_dimensions) + len(observation_dimensions) > MAX_DIMENSIONS:
            raise NorgesBankResponseError(
                f"policy-rate dimensions exceeds limit of {MAX_DIMENSIONS}"
            )

        dim_ids, dim_values = _parse_dimensions(series_dimensions, "policy-rate series")
        _parse_dimensions(observation_dimensions, "policy-rate observation")
        attribute_definitions = _series_attribute_definitions(structure, "policy-rate")
        _validate_series_entries(
            series,
            "policy-rate",
            include_observations=True,
        )
        time_dimension = next(
            (
                dimension
                for dimension in observation_dimensions
                if dimension.get("id") == "TIME_PERIOD"
            ),
            None,
        )
        if time_dimension is None:
            raise NorgesBankResponseError("TIME_PERIOD dimension is missing")

        for series_key, series_data in series.items():
            series_data = _bounded_dict(
                series_data, "policy-rate series data", _MAX_SERIES_FIELDS
            )
            observations = _bounded_dict(
                series_data.get("observations", {}),
                "policy-rate observations",
                MAX_OBSERVATIONS_PER_SERIES,
            )

            selected = _resolve_dimensions(dim_ids, dim_values, series_key)
            if selected is None or not (
                selected.get("FREQ", {}).get("id") == FREQUENCY
                and selected.get("INSTRUMENT_TYPE", {}).get("id") == "KPRA"
                and selected.get("TENOR", {}).get("id") == "SD"
                and selected.get("UNIT_MEASURE", {}).get("id") == "R"
            ):
                continue

            latest = _latest_observation(
                observations,
                time_dimension.get("values", []),
            )
            if latest is None:
                continue

            value, observation_date = latest
            attributes = _resolve_attributes(
                attribute_definitions,
                _bounded_list(
                    series_data.get("attributes", []),
                    "policy-rate series attributes",
                    MAX_ATTRIBUTES,
                ),
            )
            return PolicyRate(
                value=value,
                observation_date=observation_date,
                decimal_places=_optional_int(attributes.get("DECIMALS", {}).get("id")),
            )

        raise NorgesBankResponseError("Policy-rate series is missing")

    async def _get_json(self, url: str) -> dict[str, Any]:
        try:
            # Apply the byte budget to exactly the representation that JSON will parse.
            async with self._session.get(
                url,
                timeout=20,
                headers={"Accept-Encoding": "identity"},
                auto_decompress=False,
                allow_redirects=False,
            ) as response:
                response.raise_for_status()
                content_encoding = response.headers.get("Content-Encoding")
                if (
                    content_encoding is not None
                    and content_encoding.strip().lower() not in {"", "identity"}
                ):
                    raise NorgesBankResponseError(
                        "API returned an unsupported compressed response"
                    )
                if (
                    response.content_length is not None
                    and response.content_length > MAX_RESPONSE_BYTES
                ):
                    raise NorgesBankResponseError(
                        f"API response exceeds limit of {MAX_RESPONSE_BYTES} bytes"
                    )

                body = bytearray()
                while chunk := await response.content.read(
                    min(_READ_CHUNK_BYTES, MAX_RESPONSE_BYTES + 1 - len(body))
                ):
                    body.extend(chunk)
                    if len(body) > MAX_RESPONSE_BYTES:
                        raise NorgesBankResponseError(
                            f"API response exceeds limit of {MAX_RESPONSE_BYTES} bytes"
                        )

                payload = json.loads(body)
        except (ClientError, TimeoutError, ValueError, RecursionError) as err:
            raise NorgesBankConnectionError(str(err)) from err

        if not isinstance(payload, dict):
            raise NorgesBankResponseError("API returned a non-object response")
        _validate_json_limits(payload)
        return payload


def _validate_json_limits(payload: Any) -> None:
    """Reject JSON that exceeds the client's structural work budget."""
    items = 0
    pending: list[tuple[Any, int]] = [(payload, 0)]

    while pending:
        value, depth = pending.pop()
        if depth > MAX_JSON_DEPTH:
            raise NorgesBankResponseError(
                f"API response nesting exceeds limit of {MAX_JSON_DEPTH}"
            )

        if isinstance(value, str):
            if len(value) > MAX_STRING_LENGTH:
                raise NorgesBankResponseError(
                    f"API response string exceeds limit of {MAX_STRING_LENGTH}"
                )
            continue

        if isinstance(value, list):
            items += len(value)
            if items > MAX_JSON_ITEMS:
                raise NorgesBankResponseError(
                    f"API response items exceeds limit of {MAX_JSON_ITEMS}"
                )
            pending.extend((item, depth + 1) for item in value)
            continue

        if isinstance(value, dict):
            items += len(value)
            if items > MAX_JSON_ITEMS:
                raise NorgesBankResponseError(
                    f"API response items exceeds limit of {MAX_JSON_ITEMS}"
                )
            for key, item in value.items():
                if len(key) > MAX_STRING_LENGTH:
                    raise NorgesBankResponseError(
                        f"API response key exceeds limit of {MAX_STRING_LENGTH}"
                    )
                pending.append((item, depth + 1))


def _bounded_list(value: Any, label: str, limit: int) -> list[Any]:
    """Return a list after enforcing its cardinality limit."""
    if not isinstance(value, list):
        raise NorgesBankResponseError(f"{label} is not a list")
    if len(value) > limit:
        raise NorgesBankResponseError(f"{label} exceeds limit of {limit}")
    return value


def _bounded_dict(
    value: Any,
    label: str,
    limit: int | None = None,
) -> dict[str, Any]:
    """Return an object after enforcing its cardinality limit."""
    if not isinstance(value, dict):
        raise NorgesBankResponseError(f"{label} is not an object")
    if limit is not None and len(value) > limit:
        raise NorgesBankResponseError(f"{label} exceeds limit of {limit}")
    return value


def _parse_dimensions(
    value: Any,
    context: str,
) -> tuple[list[str], dict[str, list[dict[str, Any]]]]:
    """Validate bounded SDMX dimensions and return their indexed values."""
    dimensions = _bounded_list(value, f"{context} dimensions", MAX_DIMENSIONS)
    dimension_ids: list[str] = []
    dimension_values: dict[str, list[dict[str, Any]]] = {}

    for dimension in dimensions:
        definition = _bounded_dict(dimension, f"{context} dimension")
        dimension_id = _required_string(definition.get("id"), f"{context} dimension id")
        if dimension_id in dimension_values:
            raise NorgesBankResponseError(
                f"{context} contains duplicate dimension {dimension_id}"
            )
        values = _bounded_list(
            definition.get("values", []),
            f"{context} dimension values",
            MAX_VALUES_PER_DIMENSION,
        )
        for item in values:
            _bounded_dict(item, f"{context} dimension value")
        dimension_ids.append(dimension_id)
        dimension_values[dimension_id] = values

    return dimension_ids, dimension_values


def _series_attribute_definitions(
    structure: Any,
    context: str,
) -> list[dict[str, Any]]:
    """Validate SDMX attribute definitions and return series attributes."""
    structure = _bounded_dict(structure, f"{context} structure")
    groups = _bounded_dict(
        structure.get("attributes", {}),
        f"{context} attribute groups",
        _MAX_ATTRIBUTE_GROUPS,
    )
    total_definitions = 0
    total_values = 0
    series_definitions: list[dict[str, Any]] = []

    for group_name, raw_definitions in groups.items():
        definitions = _bounded_list(
            raw_definitions, f"{context} {group_name} attributes", MAX_ATTRIBUTES
        )
        total_definitions += len(definitions)
        if total_definitions > MAX_ATTRIBUTES:
            raise NorgesBankResponseError(
                f"{context} attributes exceeds limit of {MAX_ATTRIBUTES}"
            )
        for definition in definitions:
            definition = _bounded_dict(definition, f"{context} attribute definition")
            values = _bounded_list(
                definition.get("values", []),
                f"{context} attribute values",
                MAX_ATTRIBUTE_VALUES,
            )
            for item in values:
                _bounded_dict(item, f"{context} attribute value")
            total_values += len(values)
            if total_values > MAX_TOTAL_ATTRIBUTE_VALUES:
                raise NorgesBankResponseError(
                    f"{context} attribute values exceeds limit of "
                    f"{MAX_TOTAL_ATTRIBUTE_VALUES}"
                )
        if group_name == "series":
            series_definitions = definitions

    return series_definitions


def _validate_series_entries(
    series: dict[str, Any],
    context: str,
    *,
    include_observations: bool,
) -> None:
    """Validate per-series attribute and observation collection budgets."""
    total_observations = 0

    for series_data in series.values():
        series_data = _bounded_dict(
            series_data, f"{context} series data", _MAX_SERIES_FIELDS
        )
        _bounded_list(
            series_data.get("attributes", []),
            f"{context} series attributes",
            MAX_ATTRIBUTES,
        )
        if not include_observations:
            continue

        observations = _bounded_dict(
            series_data.get("observations", {}),
            f"{context} observations",
            MAX_OBSERVATIONS_PER_SERIES,
        )
        total_observations += len(observations)
        if total_observations > MAX_TOTAL_OBSERVATIONS:
            raise NorgesBankResponseError(
                f"{context} total observations exceeds limit of "
                f"{MAX_TOTAL_OBSERVATIONS}"
            )
        for observation in observations.values():
            if (
                isinstance(observation, list)
                and len(observation) > MAX_OBSERVATION_FIELDS
            ):
                raise NorgesBankResponseError(
                    f"{context} observation fields exceeds limit of "
                    f"{MAX_OBSERVATION_FIELDS}"
                )


def _required_string(value: Any, label: str) -> str:
    """Return a required bounded string field."""
    if not isinstance(value, str) or not value:
        raise NorgesBankResponseError(f"{label} is not a non-empty string")
    if len(value) > MAX_STRING_LENGTH:
        raise NorgesBankResponseError(f"{label} exceeds limit of {MAX_STRING_LENGTH}")
    return value


def _currency_code(value: Any, label: str) -> str:
    """Accept three-letter currency codes and the import-weighted I44 index."""
    code = _required_string(value, label)
    if code != "I44" and _CURRENCY_CODE_PATTERN.fullmatch(code) is None:
        raise NorgesBankResponseError(
            f"{label} must be an uppercase three-letter currency code or I44"
        )
    return code


def _optional_string(value: Any, default: str, label: str) -> str:
    """Return an optional bounded string field."""
    if value is None or value == "":
        return default
    if not isinstance(value, str):
        raise NorgesBankResponseError(f"{label} is not a string")
    if len(value) > MAX_STRING_LENGTH:
        raise NorgesBankResponseError(f"{label} exceeds limit of {MAX_STRING_LENGTH}")
    return value


def _resolve_attributes(
    definitions: list[dict[str, Any]],
    values: list[int | None],
) -> dict[str, dict[str, Any]]:
    """Resolve SDMX indexed attributes to their value objects."""
    if len(definitions) > MAX_ATTRIBUTES or len(values) > MAX_ATTRIBUTES:
        raise NorgesBankResponseError(
            f"series attributes exceeds limit of {MAX_ATTRIBUTES}"
        )
    resolved: dict[str, dict[str, Any]] = {}

    for definition, raw_index in zip(definitions, values, strict=False):
        if raw_index is None:
            continue
        try:
            attribute_values = _bounded_list(
                definition.get("values", []),
                "attribute values",
                MAX_ATTRIBUTE_VALUES,
            )
            resolved[definition["id"]] = attribute_values[int(raw_index)]
        except (KeyError, IndexError, TypeError, ValueError):
            continue

    return resolved


def _resolve_dimensions(
    dimension_ids: list[str],
    dimension_values: dict[str, list[dict[str, Any]]],
    series_key: str,
) -> dict[str, dict[str, Any]] | None:
    """Resolve an SDMX series key to dimension values."""
    key_parts = series_key.split(":")
    if len(key_parts) != len(dimension_ids):
        return None

    selected: dict[str, dict[str, Any]] = {}
    for dim_id, raw_index in zip(dimension_ids, key_parts, strict=True):
        try:
            selected[dim_id] = dimension_values[dim_id][int(raw_index)]
        except (KeyError, TypeError, ValueError, IndexError):
            return None
    return selected


def _latest_observation(
    observations: dict[str, list[Any]],
    time_values: list[dict[str, Any]],
) -> tuple[float, str] | None:
    """Return the latest valid SDMX observation and its date."""
    if len(observations) > MAX_OBSERVATIONS_PER_SERIES:
        raise NorgesBankResponseError(
            f"observations exceeds limit of {MAX_OBSERVATIONS_PER_SERIES} per series"
        )
    if len(time_values) > MAX_VALUES_PER_DIMENSION:
        raise NorgesBankResponseError(
            f"time values exceeds limit of {MAX_VALUES_PER_DIMENSION}"
        )

    latest: tuple[str, float] | None = None
    for raw_index, observation in observations.items():
        if not isinstance(observation, list):
            continue
        if len(observation) > MAX_OBSERVATION_FIELDS:
            raise NorgesBankResponseError(
                f"observation fields exceeds limit of {MAX_OBSERVATION_FIELDS}"
            )
        try:
            index = int(raw_index)
            if index < 0 or not observation or observation[0] is None:
                continue
            value = float(observation[0])
            time_value = time_values[index]
            observation_date = date.fromisoformat(
                time_value.get("id") or time_value.get("name") or ""
            ).isoformat()
        except (
            AttributeError,
            IndexError,
            KeyError,
            TypeError,
            ValueError,
            OverflowError,
        ):
            continue
        if math.isfinite(value) and (latest is None or observation_date > latest[0]):
            latest = (observation_date, value)
    if latest is None:
        return None

    observation_date, value = latest
    return value, observation_date


def _parse_unit_multiplier(value: Any) -> int:
    """Return a supported multiplier from an SDMX attribute value."""
    if value is None:
        return 0
    if isinstance(value, str):
        if value == "0":
            return 0
        if value == "2":
            return 2
    elif (
        isinstance(value, int)
        and not isinstance(value, bool)
        and value in _SUPPORTED_UNIT_MULTIPLIERS
    ):
        return value
    raise NorgesBankResponseError("Unsupported UNIT_MULT in API response")


def _optional_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
