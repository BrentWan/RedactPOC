import unittest

import enterprise_price_table_loader as loader

MIX = {"table_read": 0.5, "table_write": 0.3, "blob_write": 0.1, "blob_read": 0.1}


class PriceTableLoaderTests(unittest.TestCase):
    def setUp(self):
        self.template = loader.load_template()

    def test_raw_template_fails_closed_on_null_fields(self):
        with self.assertRaises(loader.report.ReportError) as ctx:
            loader.report.validate_price_table(self.template)
        self.assertIn("storage_price_per_10k_transactions", str(ctx.exception))
        self.assertIn("hosting_cost_per_worker_hour", str(ctx.exception))

    def test_missing_mix_or_hosting_refuses(self):
        with self.assertRaises(loader.PriceTableError):
            loader.build_price_table(self.template, None, {"plan": "premium", "instance_memory_gb": 4, "vcpu": 1})
        with self.assertRaises(loader.PriceTableError):
            loader.build_price_table(self.template, MIX, None)

    def test_mix_must_sum_to_one_and_use_known_operations(self):
        with self.assertRaises(loader.PriceTableError):
            loader.blended_storage_price(self.template, {"table_read": 0.5})
        with self.assertRaises(loader.PriceTableError):
            loader.blended_storage_price(self.template, {"queue_read": 1.0})

    def test_built_table_validates_and_blends(self):
        table = loader.build_price_table(self.template, MIX, {"plan": "flex_on_demand", "instance_memory_gb": 2})
        prices = loader.report.validate_price_table(table)
        self.assertAlmostEqual(prices["storage_price_per_10k_transactions"],
                               0.8 * 0.00036 + 0.1 * 0.059 + 0.1 * 0.0047)
        self.assertAlmostEqual(prices["hosting_cost_per_worker_hour"], 2 * 3600 * 0.000037)
        self.assertEqual(table["currency"], "USD")
        self.assertIn("NOT A CONTRACT RATE", table["source"])

    def test_zrs_changes_blob_write_price(self):
        lrs = loader.blended_storage_price(self.template, {"blob_write": 1.0}, "LRS")
        zrs = loader.blended_storage_price(self.template, {"blob_write": 1.0}, "ZRS")
        self.assertGreater(zrs, lrs)

    def test_premium_needs_vcpu(self):
        with self.assertRaises(loader.PriceTableError):
            loader.worker_hour_price(self.template, {"plan": "premium", "instance_memory_gb": 3.5})
        self.assertAlmostEqual(
            loader.worker_hour_price(self.template, {"plan": "premium", "instance_memory_gb": 3.5, "vcpu": 1}),
            0.185 + 3.5 * 0.0132)


if __name__ == "__main__":
    unittest.main()
