# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import json

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator

from lionagi.service.connections.endpoint import Endpoint, _NonRetryableClientError
from lionagi.service.connections.endpoint_config import EndpointConfig
from lionagi.service.resilience import APIClientError

from ._config import ContextDevConfigs


class ContextHighlightsOptions(BaseModel):
    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

    enabled: bool = True
    max_characters: int = Field(default=4000, alias="maxCharacters", ge=100, le=20000)


class ContextSearchRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

    query: str = Field(min_length=1, max_length=500, description="What to search for.")
    num_results: int = Field(default=10, alias="numResults", ge=1, le=100, strict=True)
    highlights_options: ContextHighlightsOptions = Field(
        default_factory=ContextHighlightsOptions, alias="highlightsOptions"
    )

    @field_validator("query")
    @classmethod
    def nonblank_query(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Search query must not be blank")
        return value


@ContextDevConfigs.SEARCH.register
class ContextSearchEndpoint(Endpoint):
    def __init__(self, config: EndpointConfig = None, **kwargs):
        if config is None:
            kwargs.setdefault("serialize_by_alias", True)
            kwargs.setdefault("timeout", 30)
        super().__init__(config=config, **kwargs)

    async def _request_attempt(
        self,
        *,
        payload,
        headers,
        body_kwargs,
        request_kwargs,
        response_mode,
        error_context,
        _routing_scope=None,
    ):
        # Provider errors may echo the key. Neither their text nor their request/response
        # objects may enter the exception chain kept by iModel and its retry layer.
        failure = None
        content = bytearray()
        try:
            client, request_kwargs = self._client_for_request(request_kwargs)
            request_kwargs.setdefault("follow_redirects", False)
            async with client:
                async with client.stream(
                    method=self.config.method,
                    url=self.config.full_url,
                    headers=headers,
                    **body_kwargs,
                    **request_kwargs,
                ) as response:
                    status = response.status_code
                    if status != 200:
                        retry_after = response.headers.get("retry-after", "")
                        safe_headers = {}
                        if (
                            retry_after.isascii()
                            and retry_after.isdigit()
                            and len(retry_after) <= 5
                            and int(retry_after) <= 86400
                        ):
                            safe_headers["retry-after"] = retry_after
                        failure = APIClientError(
                            f"Context search failed with HTTP {status}",
                            status_code=status,
                            headers=safe_headers,
                        )
                    else:
                        async for chunk in response.aiter_bytes(chunk_size=65536):
                            if len(content) + len(chunk) > 2 * 1024 * 1024:
                                failure = APIClientError("Context search response exceeds 2 MiB")
                                break
                            content.extend(chunk)
        except (httpx.HTTPError, UnicodeError, ValueError):
            failure = APIClientError("Context search request failed")
        if failure is not None:
            if (
                failure.status_code is not None
                and 300 <= failure.status_code < 500
                and failure.status_code != 429
            ):
                raise _NonRetryableClientError(failure) from failure
            raise failure
        if response_mode == "bytes":
            return bytes(content)
        try:
            body = json.loads(content)
        except (ValueError, UnicodeError, RecursionError):
            body = None
        if not isinstance(body, dict) or not isinstance(body.get("results"), list):
            raise APIClientError("Context search returned an invalid response")
        return body


__all__ = ("ContextHighlightsOptions", "ContextSearchRequest", "ContextSearchEndpoint")
