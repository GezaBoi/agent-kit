from test_isolation import IsolatedTestCase

from tools.usage_pricing import price_call


class UsagePricingTests(IsolatedTestCase):
    def test_unlisted_model_uses_provider_and_model_rates_per_component(self):
        rates = {
            "example-model": {"inputPerToken": 1.0, "outputPerToken": 2.0},
            "example-provider/example-model": {"inputPerToken": 5.0},
        }
        result = price_call("example-provider", "example-model", (2, 0, 0, 3), rates)
        self.assertEqual(result.total, 16.0)
        self.assertEqual(result.known_subtotal, 16.0)
        self.assertTrue(result.complete)
        self.assertFalse(result.estimated)
        self.assertEqual(result.component_rates["input"].reference, "example-provider/example-model")
        self.assertEqual(result.component_rates["output"].reference, "example-model")

    def test_claude_rates_prefer_exact_then_equivalent_then_bare_per_component(self):
        rates = {
            "CLAUDE-CODE/sonnet": {"outputPerToken": 0},
            "anthropic/sonnet": {"outputPerToken": 5, "cacheReadPerToken": 0},
            "sonnet": {"inputPerToken": 1, "cacheReadPerToken": 2, "outputPerToken": 3},
        }
        result = price_call("claude-code", "sonnet", (2, 3, 0, 4), rates)
        self.assertEqual(result.total, 2)
        self.assertEqual(result.component_rates["output"].reference, "CLAUDE-CODE/sonnet")
        self.assertEqual(result.component_rates["cache_read"].reference, "anthropic/sonnet")
        self.assertEqual(result.component_rates["input"].reference, "sonnet")

    def test_explicit_zero_write_and_read_are_known(self):
        rates = {"example-model": {
            "inputPerToken": 3.0, "cacheReadPerToken": 0.0, "cacheWritePerToken": 0.0,
        }}
        result = price_call("claude-code", "example-model", (1, 7, 9, 0), rates)
        self.assertEqual(result.total, 3.0)
        self.assertEqual(result.cache_read_rate, 0.0)
        self.assertEqual(result.component_rates["cache_write"].source, "configured")

    def test_missing_write_rate_keeps_known_subtotal_and_carry_rate(self):
        rates = {"example-model": {
            "inputPerToken": 2.0, "cacheReadPerToken": 0.5, "outputPerToken": 3.0,
        }}
        result = price_call("codex", "example-model", (1, 0, 200, 1), rates)
        self.assertEqual(result.known_subtotal, 5.0)
        self.assertIsNone(result.total)
        self.assertFalse(result.complete)
        self.assertEqual(result.missing_components, ("cache_write",))
        self.assertEqual(result.cache_read_rate, 0.5)

    def test_zero_counts_require_no_rates(self):
        result = price_call("codex", "example-model", (0, 0, 0, 0), {})
        self.assertEqual(result.total, 0.0)
        self.assertIsNone(result.cache_read_rate)
        self.assertFalse(result.estimated)

    def test_claude_ttl_multipliers_apply_to_separate_write_buckets(self):
        rates = {"example-model": {"inputPerToken": 4.0}}
        result = price_call("claude-code", "example-model", (0, 0, 10, 0), rates, long_write=3)
        self.assertEqual(result.total, 7 * 5 + 3 * 8)
        self.assertEqual(result.component_rates["cache_write_long"].source, "claude-write-multiplier")
        self.assertTrue(result.component_rates["cache_write"].estimated)
        self.assertTrue(result.component_rates["cache_write_long"].estimated)
        self.assertTrue(result.estimated)
        self.assertEqual(price_call("claude", "example-model", (0, 0, 10, 0), rates).total, 50.0)

    def test_claude_ttl_explicit_rates_override_multipliers(self):
        rates = {"example-model": {
            "inputPerToken": 4.0, "cacheWritePerToken": 6.0, "cacheWriteLongPerToken": 0.0,
        }}
        result = price_call("anthropic", "example-model", (0, 0, 10, 0), rates, long_write=3)
        self.assertEqual(result.total, 42.0)
        self.assertEqual(result.component_rates["cache_write_long"].source, "configured")
        self.assertFalse(result.estimated)

    def test_overflowing_claude_write_rate_is_unavailable(self):
        rates = {"example-model": {"inputPerToken": 1.5e308, "cacheReadPerToken": 0.5}}
        result = price_call("claude-code", "example-model", (0, 2, 2, 0), rates, long_write=1)
        self.assertEqual(result.known_subtotal, 1.0)
        self.assertIsNone(result.total)
        self.assertEqual(result.missing_components, ("cache_write", "cache_write_long"))
        self.assertNotIn("cache_write", result.component_rates)
        self.assertNotIn("cache_write_long", result.component_rates)
        self.assertEqual(result.cache_read_rate, 0.5)

    def test_overflowing_component_product_keeps_finite_subtotal(self):
        rates = {"example-model": {"inputPerToken": 1e308, "cacheReadPerToken": 0.5}}
        result = price_call("codex", "example-model", (2, 4, 0, 0), rates)
        self.assertEqual(result.known_subtotal, 2.0)
        self.assertIsNone(result.total)
        self.assertEqual(result.missing_components, ("input",))

    def test_subtotal_overflow_marks_component_unavailable(self):
        rates = {"example-model": {"inputPerToken": 1e308, "outputPerToken": 1e308}}
        result = price_call("codex", "example-model", (1, 0, 0, 1), rates)
        self.assertEqual(result.known_subtotal, 1e308)
        self.assertIsNone(result.total)
        self.assertEqual(result.missing_components, ("output",))

    def test_unrepresentable_token_count_preserves_explicit_zero(self):
        rates = {"example-model": {"inputPerToken": 1.0, "outputPerToken": 0.0}}
        result = price_call("codex", "example-model", (10**400, 0, 0, 10**400), rates)
        self.assertEqual(result.known_subtotal, 0.0)
        self.assertIsNone(result.total)
        self.assertEqual(result.missing_components, ("input",))

    def test_claude_short_rate_alone_does_not_determine_long_rate(self):
        rates = {"example-model": {"cacheWritePerToken": 6.0}}
        result = price_call("claude-code", "example-model", (0, 0, 10, 0), rates, long_write=3)
        self.assertEqual(result.known_subtotal, 42.0)
        self.assertEqual(result.missing_components, ("cache_write_long",))
        self.assertIsNone(result.total)

    def test_long_write_cannot_exceed_total_write(self):
        with self.assertRaises(ValueError):
            price_call("claude", "example-model", (0, 0, 1, 0), {}, long_write=2)

    def test_review_uses_direct_rates_before_profile_estimate(self):
        rates = {
            "codex/codex-auto-review": {"inputPerToken": 0.0, "cacheReadPerToken": 4.0},
            "codex-auto-review": {"inputPerToken": 9.0},
            "example-provider/example-reviewer": {"inputPerToken": 1.0, "outputPerToken": 3.0},
        }
        result = price_call("codex", "codex-auto-review", (5, 0, 0, 2), rates,
                            reviewer_model="example-reviewer", reviewer_provider="example-provider")
        self.assertEqual(result.total, 6.0)
        self.assertTrue(result.estimated)
        self.assertEqual(result.cache_read_rate, 4.0)
        self.assertEqual(result.component_rates["input"].source, "configured")
        self.assertEqual(result.component_rates["output"].source, "review-estimate")
        self.assertEqual(result.component_rates["output"].reference, "example-provider/example-reviewer")

    def test_review_defaults_are_estimates_and_unused_estimates_do_not_flag_total(self):
        rates = {
            "codex-auto-review": {"inputPerToken": 0.0},
            "azure_ai/gpt-6.1-sol": {"cacheReadPerToken": 0.5},
        }
        result = price_call("codex", "codex-auto-review", (1, 0, 0, 0), rates)
        self.assertEqual(result.total, 0.0)
        self.assertFalse(result.estimated)
        self.assertEqual(result.cache_read_rate, 0.5)
        self.assertTrue(result.component_rates["cache_read"].estimated)
        result = price_call("codex", "codex-auto-review", (1, 2, 0, 1), {})
        self.assertAlmostEqual(result.total, 12.2e-6)
        self.assertTrue(result.estimated)

    def test_unpriced_reviewer_profile_keeps_missing_components(self):
        rates = {
            "example-reviewer": {"cacheReadPerToken": 0.5},
            "azure_ai/gpt-6.1-sol": {"outputPerToken": 3.0},
        }
        result = price_call("codex", "codex-auto-review", (0, 2, 0, 1), rates,
                            reviewer_model="example-reviewer")
        self.assertIsNone(result.total)
        self.assertEqual(result.known_subtotal, 1.0)
        self.assertEqual(result.missing_components, ("output",))
        self.assertTrue(result.estimated)

    def test_minimax_long_context_estimate_preserves_explicit_components(self):
        rates = {
            "MiniMax-M3": {"inputPerToken": 3e-6, "cacheWritePerToken": 0.0},
            "opencode/minimax/MiniMax-M3": {"outputPerToken": 2e-6},
        }
        result = price_call("opencode/minimax", "MiniMax-M3", (2, 512_001, 3, 5), rates)
        self.assertTrue(result.complete)
        self.assertTrue(result.estimated)
        self.assertEqual(result.cache_read_rate, .12e-6)
        self.assertAlmostEqual(result.total, 16e-6 + 512_001 * .12e-6)

    def test_minimax_comparison_tier_includes_all_prompt_tokens(self):
        short = price_call("minimax", "MiniMax-M3", (200_001, 311_998, 1, 1), {})
        long = price_call("minimax", "MiniMax-M3", (200_001, 311_998, 2, 1), {})
        self.assertEqual(short.cache_read_rate, .06e-6)
        self.assertEqual(long.cache_read_rate, .12e-6)
        self.assertAlmostEqual(long.total, (200_003 * .60 + 311_998 * .12 + 2.40) * 1e-6)
        self.assertEqual(long.component_rates["cache_write"].source, "minimax-write-estimate")
        flash = price_call("minimax", "MiniMax-M3.1-Flash", (600_000, 1, 0, 1), {})
        self.assertAlmostEqual(flash.total, (600_000 * .15 + .015 + .60) * 1e-6)
