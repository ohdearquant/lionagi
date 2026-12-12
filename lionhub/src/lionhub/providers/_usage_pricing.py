"""Price observable provider responses without loading price tables for unrelated endpoints."""


def _estimate_api_usage_cost(
    provider: str,
    endpoint: str,
    served_model: str,
    usage: dict,
    payload: dict,
    sent_tier: str | None = None,
) -> tuple[int | None, str | None]:
    if (provider, endpoint) == ("anthropic", "messages"):
        from .anthropic.accounts._pricing import estimate_response_cost

        if sent_tier is not None:
            payload = {**payload, "service_tier": sent_tier}
        return estimate_response_cost(served_model, usage, payload)
    return None, None
