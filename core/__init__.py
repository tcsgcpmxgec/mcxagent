"""Core package for MCX trading agent specifications and configuration."""

from core.config import AppConfig, SecretManagerConfigLoader, get_config
from core.contracts import (
    CONTRACTS,
    CRUDEOIL,
    CRUDEOILM,
    ContractSpec,
    calculate_point_value,
    get_contract_spec,
    get_contract_specs,
    get_lot_size,
    get_multiplier,
    normalize_base_symbol,
)

__all__ = [
    "AppConfig",
    "CONTRACTS",
    "CRUDEOIL",
    "CRUDEOILM",
    "ContractSpec",
    "SecretManagerConfigLoader",
    "calculate_point_value",
    "get_config",
    "get_contract_spec",
    "get_contract_specs",
    "get_lot_size",
    "get_multiplier",
    "normalize_base_symbol",
]
