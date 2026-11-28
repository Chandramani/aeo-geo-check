import unittest

from agent_readiness_check.evaluation.tasks import prompts, score, validate_tasks


class TaskTests(unittest.TestCase):
    def setUp(self):
        self.url = "https://example.com/product"
        self.pages = {
            self.url: {
                "url": self.url,
                "title": "Price",
                "text": "The plan costs 12 dollars per month.",
                "snapshot_sha256": "abc",
            }
        }
        self.task = {
            "id": "price",
            "question": "What is the monthly price?",
            "source_urls": [self.url],
            "requested_fields": ["price"],
            "answerable": True,
            "review_status": "reviewed",
            "reviewer": "Fixture author",
            "expected_facts": [
                {
                    "field": "price",
                    "accepted_values": ["12 dollars"],
                    "source_url": self.url,
                }
            ],
            "snapshot_sha256": {self.url: "abc"},
        }
        self.good = {
            "answerable": True,
            "facts": [
                {
                    "field": "price",
                    "value": "12 dollars",
                    "source_url": self.url,
                    "quote": "The plan costs 12 dollars per month.",
                }
            ],
        }

    def test_facts_and_quotes_are_separately_checked(self):
        report = score([self.task], {"price": self.good}, self.pages)
        self.assertEqual(report["task_success"], 1)
        self.assertEqual(report["quote_support"], 1)
        self.good["facts"][0]["quote"] = "Some other text from elsewhere"
        report = score([self.task], {"price": self.good}, self.pages)
        self.assertEqual(report["fact_precision"], 1)
        self.assertEqual(report["task_success"], 0)

    def test_missing_predictions_are_failures_not_skipped(self):
        report = score([self.task], {}, self.pages)
        self.assertEqual(report["error_rate"], 1)
        self.assertEqual(report["fact_recall"], 0)

    def test_unanswerable_and_extra_facts(self):
        self.task.update(answerable=False, expected_facts=[])
        self.assertEqual(
            score(
                [self.task], {"price": {"answerable": False, "facts": []}}, self.pages
            )["correct_abstention"],
            1,
        )
        self.assertEqual(
            score([self.task], {"price": self.good}, self.pages)["task_success"], 0
        )

    def test_drafts_and_stale_references_cannot_be_scored(self):
        self.task["review_status"] = "draft"
        with self.assertRaisesRegex(ValueError, "reviewed"):
            validate_tasks([self.task])
        self.task["review_status"] = "reviewed"
        self.task["snapshot_sha256"][self.url] = "old"
        with self.assertRaisesRegex(ValueError, "stale"):
            prompts([self.task], self.pages)

    def test_gold_labels_are_not_in_model_prompt(self):
        text = prompts([self.task], self.pages)[0]["prompt"]
        self.assertNotIn("accepted_values", text)
        self.assertNotIn("reviewer", text)
        self.assertIn(
            "12 dollars", text
        )  # information is in the actual source, not leaked as a gold label

    def test_requested_fields_do_not_reveal_answerability(self):
        import copy

        negative = copy.deepcopy(self.task)
        negative.update(answerable=False, expected_facts=[])
        self.assertEqual(
            prompts([self.task], self.pages), prompts([negative], self.pages)
        )
