"""Estimate text-model token costs using an explicitly configured retail price."""
from decimal import Decimal, InvalidOperation


class CostError(Exception):
    pass


def pricing_for(settings):
    ai = settings.get("ai")
    if not isinstance(ai, dict) or not isinstance(ai.get("pricing"), dict):
        raise CostError("AI pricing is not configured")
    pricing = ai["pricing"]
    if (pricing.get("currency") != "USD" or pricing.get("deployment") != ai.get("deployment")
            or not isinstance(pricing.get("response_model"), str) or not pricing["response_model"]):
        raise CostError("AI pricing does not match the configured deployment")
    rates = []
    for key in ("input_per_million", "cached_input_per_million", "output_per_million"):
        value = pricing.get(key)
        if not isinstance(value, str):
            raise CostError(f"AI pricing {key} must be a decimal string")
        try:
            rate = Decimal(value)
        except InvalidOperation as error:
            raise CostError(f"AI pricing {key} is invalid") from error
        if not rate.is_finite() or rate < 0:
            raise CostError(f"AI pricing {key} is invalid")
        rates.append(rate)
    return pricing["response_model"], rates


def estimate_ai_cost(pricing, usage, model):
    expected_model, rates = pricing
    if model != expected_model:
        raise CostError("Model response does not match the configured pricing; AI cost unknown")
    if not isinstance(usage, dict) or not isinstance(usage.get("input_tokens_details"), dict):
        raise CostError("Model token usage is unavailable; AI cost unknown")
    counts = [usage.get("input_tokens"), usage["input_tokens_details"].get("cached_tokens"),
              usage.get("output_tokens")]
    if any(isinstance(n, bool) or not isinstance(n, int) or n < 0 for n in counts):
        raise CostError("Model token usage is invalid; AI cost unknown")
    total_input, cached, output = counts
    if cached > total_input:
        raise CostError("Cached tokens exceed input tokens; AI cost unknown")
    amount = ((total_input - cached) * rates[0] + cached * rates[1] + output * rates[2]) / 1_000_000
    return float(amount)
