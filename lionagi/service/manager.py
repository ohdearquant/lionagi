# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from lionagi._removed import warn_method
from lionagi.ln import is_same_dtype
from lionagi.ln.concurrency import gather
from lionagi.protocols._concepts import Manager

from .imodel import iModel


class iModelManager(Manager):  # noqa: N801 — mirrors iModel naming
    def __init__(self, *args: iModel, **kwargs):
        super().__init__()

        self._registry: dict[str, iModel] = {}
        if args:
            if not is_same_dtype(args, iModel):
                raise TypeError("Input models are not instances of iModel")
            for model in args:
                self.register_imodel(model.endpoint.endpoint, model)

        if kwargs:
            for name, model in kwargs.items():
                self.register_imodel(name, model)

    @property
    def registry(self) -> dict[str, iModel]:
        warn_method("Branch.mdls.registry")
        return self._registry

    @registry.setter
    def registry(self, value: dict[str, iModel]) -> None:
        warn_method("Branch.mdls.registry")
        self._registry = value

    @property
    def chat(self) -> iModel | None:
        return self._registry.get("chat", None)

    @property
    def parse(self) -> iModel | None:
        return self._registry.get("parse", None)

    def register_imodel(self, name: str, model: iModel):
        if isinstance(model, iModel):
            self._registry[name] = model
        else:
            raise TypeError("Input model is not an instance of iModel")

    async def shutdown(self, *, per_model_timeout: float = 10.0) -> None:
        """Close every registered iModel concurrently, with a per-model timeout.
        Idempotent; per-model failures are logged and swallowed. See docs/internals/runtime.md."""
        import asyncio
        import logging

        warn_method("Branch.mdls.shutdown")
        log = logging.getLogger("lionagi.service")

        async def _close_one(name: str, model: iModel) -> None:
            try:
                # TODO: migrate to anyio cancel scope for timeout
                await asyncio.wait_for(model.close(), timeout=per_model_timeout)
            except TimeoutError:
                log.warning(
                    "iModel shutdown timed out for %r after %.1fs",
                    name,
                    per_model_timeout,
                )
            except BaseException as exc:  # noqa: BLE001 — cancellation is BaseException
                log.warning(
                    "iModel shutdown failed for %r: %s",
                    name,
                    exc,
                    exc_info=True,
                )

        if not self._registry:
            return
        await gather(
            *(_close_one(name, model) for name, model in self._registry.items()),
            return_exceptions=True,
        )
