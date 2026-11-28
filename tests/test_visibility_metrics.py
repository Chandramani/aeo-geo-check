import copy
import unittest

from agent_readiness_check.visibility import tracker as av
from agent_readiness_check.visibility.metrics import compare_runs


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.results = av.demo_results()

    def test_citations_are_separate_from_mentions(self):
        row = self.results["responses"][0]
        row.update(
            text="An unrelated answer",
            sources=[{"url": "https://help.northwind.example/guide"}],
            error="",
        )
        self.results["config"]["brand"]["domains"] = ["northwind.example"]
        evidence = av.compute(self.results)["visibility_evidence"]
        self.assertGreaterEqual(
            evidence["citations_by_exact_host"]["help.northwind.example"], 1
        )
        self.assertIsNone(evidence["recommendation_rate_reviewed"])
        self.assertEqual(evidence["recommendation_review_coverage"], 0)

    def test_missing_responses_lower_completion_coverage(self):
        self.results["responses"] = self.results["responses"][:1]
        evidence = av.compute(self.results)["visibility_evidence"]
        self.assertLess(evidence["completion_coverage"], 0.9)
        self.assertFalse(evidence["trend_sample_ready"])
        with self.assertRaises(ValueError):
            compare_runs(self.results, self.results)

    def test_duplicate_responses_rejected(self):
        self.results["responses"].append(self.results["responses"][0])
        with self.assertRaises(ValueError):
            av.compute(self.results)

    def test_paired_comparison_and_config_mismatch(self):
        comparison = compare_runs(self.results, copy.deepcopy(self.results))
        self.assertEqual(comparison["appearance_change_prompt_mean"], 0)
        self.assertEqual(comparison["paired_prompt_bootstrap_ci95"], [0, 0])
        other = copy.deepcopy(self.results)
        other["config"]["engines"][0]["model"] = "another-model"
        with self.assertRaises(ValueError):
            compare_runs(self.results, other)

    def test_recommendations_require_review_and_cluster_repeats_stay_together(self):
        from agent_readiness_check.visibility.metrics import cluster_interval

        self.results["responses"][0]["recommendation"] = {
            "review_status": "reviewed",
            "reviewer": "Fixture author",
            "value": True,
        }
        evidence = av.compute(self.results)["visibility_evidence"]
        self.assertEqual(evidence["recommendation_rate_reviewed"], 1)
        self.assertGreater(evidence["recommendation_review_coverage"], 0)
        self.assertEqual(cluster_interval({"a": [0, 100], "b": [100, 100]}), [0, 1])
