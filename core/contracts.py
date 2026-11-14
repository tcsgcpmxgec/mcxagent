"""MCX exchange contract specifications and dynamic multiplier lookup helpers."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import re
from typing import Final


@dataclass(frozen=True, slots=True)
class ContractSpec:
    """Exchange specification for an MCX commodity derivative contract."""

    symbol: str
    name: str
    exchange: str
    lot_size: int
    point_multiplier: Decimal
    tick_size: Decimal
    currency: str = "INR"
    unit: str = "BBL"

    @property
    def tick_value(self) -> Decimal:
        """Monetary value of a single tick movement for 1 contract lot."""
        return self.point_multiplier * self.tick_size

    @property
    def pnl_multiplier(self) -> Decimal:
        """Alias for point_multiplier (₹/pt)."""
        return self.point_multiplier

    def __getitem__(self, key: str) -> object:
        """Allow dictionary-style lookup (e.g. spec['pnl_multiplier']) alongside attribute access."""
        if key == "pnl_multiplier":
            return self.point_multiplier
        if hasattr(self, key):
            return getattr(self, key)
        raise KeyError(key)


CRUDEOIL: Final[ContractSpec] = ContractSpec(
    symbol="CRUDEOIL",
    name="MCX Crude Oil",
    exchange="MCX",
    lot_size=100,
    point_multiplier=Decimal("100"),
    tick_size=Decimal("1.00"),
    currency="INR",
    unit="BBL",
)

CRUDEOILM: Final[ContractSpec] = ContractSpec(
    symbol="CRUDEOILM",
    name="MCX Crude Oil Mini",
    exchange="MCX",
    lot_size=10,
    point_multiplier=Decimal("10"),
    tick_size=Decimal("1.00"),
    currency="INR",
    unit="BBL",
)

CONTRACTS: Final[dict[str, ContractSpec]] = {
    CRUDEOIL.symbol: CRUDEOIL,
    CRUDEOILM.symbol: CRUDEOILM,
}

# Ordered longest-prefix first so CRUDEOILM matches before CRUDEOIL on full futures/options symbols.
_SORTED_BASE_SYMBOLS: Final[tuple[str, ...]] = tuple(
    sorted(CONTRACTS.keys(), key=len, reverse=True)
)
_EXCHANGE_PREFIX_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Z0-9_]+:")


def normalize_base_symbol(symbol: str) -> str:
    """Resolve an exchange or trading symbol (e.g., 'MCX:CRUDEOILM26NOVFUT') to its base contract key."""
    if not symbol or not symbol.strip():
        raise ValueError("Contract symbol must be a non-empty string.")

    cleaned = _EXCHANGE_PREFIX_RE.sub("", symbol.strip().upper())
    if cleaned in CONTRACTS:
        return cleaned

    for base_symbol in _SORTED_BASE_SYMBOLS:
        if cleaned.startswith(base_symbol):
            suffix = cleaned[len(base_symbol) :]
            # Accept standard expiry/instrument suffixes (digits, hyphen, underscore, or space)
            if not suffix or suffix[0].isdigit() or suffix[0] in ("-", "_", " "):
                return base_symbol

    raise KeyError(
        f"Unsupported contract symbol '{symbol}'. Supported contracts: {', '.join(sorted(CONTRACTS))}"
    )


def get_contract_spec(symbol: str) -> ContractSpec:
    """Look up the ContractSpec for a base or derivative trading symbol."""
    base_symbol = normalize_base_symbol(symbol)
    return CONTRACTS[base_symbol]


def get_contract_specs(symbol: str) -> ContractSpec:
    """Look up the ContractSpec for a symbol (supports both attribute and dict-key access)."""
    return get_contract_spec(symbol)


def get_multiplier(symbol: str) -> Decimal:
    """Dynamically look up the ₹/pt multiplier for a given contract symbol."""
    return get_contract_spec(symbol).point_multiplier


def get_lot_size(symbol: str) -> int:
    """Dynamically look up the lot size for a given contract symbol."""
    return get_contract_spec(symbol).lot_size


def calculate_point_value(
    symbol: str,
    points: float | int | str | Decimal,
    num_lots: int = 1,
) -> Decimal:
    """Calculate total INR value for a given point move and number of lots."""
    if num_lots <= 0:
        raise ValueError(f"num_lots must be positive, got {num_lots}.")
    spec = get_contract_spec(symbol)
    return Decimal(str(points)) * spec.point_multiplier * Decimal(num_lots)
