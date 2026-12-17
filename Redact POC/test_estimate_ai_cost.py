import unittest

from estimate_ai_cost import CostError, estimate_ai_cost, pricing_for


MODEL = "gpt-4o-2024-11-20"
SETTINGS = {"ai": {"deployment": "test", "pricing": {
    "currency": "USD", "deployment": "test", "response_model": MODEL,
    "input_per_million": "3.025", "cached_input_per_million": "1.513",
    "output_per_million": "12.10"}}}
USAGE = {"input_tokens": 1000, "input_tokens_details": {"cached_tokens": 400},
         "output_tokens": 100}


class CostTests(unittest.TestCase):
    def test_cached_tokens_are_not_charged_twice(self):
        cost = estimate_ai_cost(pricing_for(SETTINGS), USAGE, MODEL)
        self.assertAlmostEqual(cost, 0.0036302)

    def test_unversioned_response_model_uses_explicitly_configured_rates(self):
        settings = {"ai": {**SETTINGS["ai"], "pricing": {
            **SETTINGS["ai"]["pricing"], "response_model": "gpt-4o"}}}
        usage = {"input_tokens": 402, "input_tokens_details": {"cached_tokens": 0},
                 "output_tokens": 24}
        self.assertAlmostEqual(estimate_ai_cost(pricing_for(settings), usage, "gpt-4o"), 0.00150645)
        with self.assertRaises(CostError):
            estimate_ai_cost(pricing_for(settings), usage, "different-model")

    def test_invalid_or_missing_usage_and_wrong_model_are_unknown(self):
        pricing = pricing_for(SETTINGS)
        for usage, model in ((None, MODEL), ({}, MODEL),
                             ({**USAGE, "input_tokens_details": {}}, MODEL),
                             ({**USAGE, "input_tokens_details": {"cached_tokens": 1001}}, MODEL),
                             ({**USAGE, "output_tokens": True}, MODEL), (USAGE, "other-model")):
            with self.subTest(usage=usage, model=model), self.assertRaises(CostError):
                estimate_ai_cost(pricing, usage, model)

    def test_missing_or_invalid_prices_are_rejected(self):
        for settings in ({}, {"ai": {"deployment": "other", "pricing": SETTINGS["ai"]["pricing"]}},
                         {"ai": {**SETTINGS["ai"], "pricing": {
                             **SETTINGS["ai"]["pricing"], "output_per_million": "NaN"}}}):
            with self.subTest(settings=settings), self.assertRaises(CostError):
                pricing_for(settings)


if __name__ == "__main__":
    unittest.main()
