#!/usr/bin/env python3
import unittest

from tools import context_audit as audit


class ContextAuditTests(unittest.TestCase):
    def test_category_classifier(self):
        self.assertEqual(audit.classify("shell","pytest -q"),"test:pytest")
        self.assertEqual(audit.classify("Bash","git diff --stat"),"git:diff")
        self.assertEqual(audit.classify("Read"),"read:cat/sed")
        self.assertEqual(audit.classify("Edit"),"patch")
        self.assertEqual(audit.classify("Bash","rg TODO src"),"search:rg")
        self.assertEqual(audit.classify("Bash","bash -lc 'cd repo && npm run test:e2e'"),"test:npm")
        self.assertEqual(audit.classify("Bash","zsh -lc 'cd repo && pnpm exec vitest run'"),"test:vitest")
        self.assertEqual(audit.classify("Bash","swift test"),"test:swift")
        self.assertEqual(audit.classify("Bash","unrecognized-tool --flag"),"shell:command")

    def test_carry_cost_arithmetic(self):
        self.assertAlmostEqual(audit.carry_cost(120,3,0.000001),0.00036)
        self.assertEqual(audit.carry_cost(-3,10,1),0)
        self.assertEqual(audit.carry_cost(10,-2,1),0)

    def test_observed_carry_respects_cached_input_invariant(self):
        calls=[
            {"input":100,"cached":0,"cacheCreate":0,"epoch":0},
            {"input":100,"cached":40,"cacheCreate":0,"epoch":0},
            {"input":100,"cached":40,"cacheCreate":0,"epoch":0},
            {"input":20,"cached":0,"cacheCreate":0,"epoch":1},
        ]
        tools=[{"callIndex":0,"epoch":0,"size":70,"category":"read:cat/sed"}]
        carried,cached_cost=audit.attribute_carry(calls,tools,0.01)
        self.assertEqual(tools[0]["attributedSize"],40)
        self.assertAlmostEqual(carried,0.8)
        self.assertAlmostEqual(cached_cost,0.8)
        self.assertLessEqual(carried,cached_cost)


if __name__=="__main__": unittest.main()
