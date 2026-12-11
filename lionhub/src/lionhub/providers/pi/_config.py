# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from enum import Enum

from lionagi.service.connections.provider_config import LazyType, ProviderConfig
from lionagi.service.connections.registry import EndpointType
from lionhub.providers._model_data import provider_models


class PiConfigs(ProviderConfig, Enum):
    CLI = (
        "query_cli",
        ["cli", "code"],
        EndpointType.AGENTIC,
        LazyType("lionhub.providers.pi.cli:PiCodeRequest"),
    )


PiConfigs._PROVIDER = "pi"
PiConfigs._PROVIDER_ALIASES = ["pi-code", "pi_code"]


# The windows are data in this package's models.yaml.
CONTEXT_WINDOWS: dict[str, int] = provider_models(__package__, "pi").context_windows()

__all__ = ("PiConfigs", "CONTEXT_WINDOWS")
