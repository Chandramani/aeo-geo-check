import contextlib
import io
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import ai_visibility as av

ROOT = Path(__file__).resolve().parent.parent


def config(**overrides):
    base = {
        "brand": {"name": "Acme Hub", "aliases": ["AcmeHub"], "domains": ["acmehub.example"]},
        "competitors": [{"name": "Bigco", "group": "leader"}, {"name": "Rival One", "group": "leader"},
                        {"name": "Nearby", "group": "peer"}],
        "prompts": ["Best tools for sales teams?", "Alternatives to Bigco?", "What is Acme Hub?"],
        "engines": [{"label": "ChatGPT", "provider": "openai"}, {"label": "Claude", "provider": "anthropic"}],
    }
    base.update(overrides)
    return av.validate_config(base)


def results_from(answers, cfg=None):
    """answers: {(prompt_id, engine): text or Exception}"""
    cfg = cfg or config()

    def ask(prompt, engine):
        number = next(p["id"] for p in cfg["prompts"] if p["text"] == prompt)
        value = answers.get((number, engine["label"]), "Nothing relevant.")
        if isinstance(value, Exception):
            raise value
        if isinstance(value, dict):
            return value
        return {"text": value, "sources": [], "model": engine["model"]}

    return av.run(cfg, ask=ask, log=lambda line: None)


ANSWERS = {
    (1, "ChatGPT"): "1. Acme Hub is a strong pick. 2. Bigco is the incumbent.",
    (1, "Claude"): "Bigco and Rival One lead. Nearby is a smaller option.",
    (2, "ChatGPT"): "Instead of Bigco, consider Rival One or AcmeHub.",
    (2, "Claude"): "Rival One is the usual alternative to Bigco.",
    (3, "ChatGPT"): "Acme Hub is a sales tool.",
    (3, "Claude"): "Acme Hub competes with Bigco.",
}


class ConfigTests(unittest.TestCase):
    def test_defaults_are_filled_in(self):
        cfg = config()
        self.assertEqual([p["id"] for p in cfg["prompts"]], [1, 2, 3])
        self.assertEqual(cfg["engines"][0]["api_key_env"], "OPENAI_API_KEY")
        self.assertEqual(cfg["engines"][1]["model"], "claude-opus-5-5")
        self.assertTrue(cfg["engines"][0]["web_search"])
        self.assertEqual((cfg["runs_per_prompt"], cfg["analysis"]["enabled"]), (1, True))
        self.assertEqual(av.planned_calls(cfg), 6)

    def test_bad_configs_are_rejected_with_a_reason(self):
        for change in [{"brand": {}}, {"prompts": []}, {"engines": []},
                       {"engines": [{"provider": "mystery"}]},
                       {"engines": [{"provider": "openai", "label": "A"}, {"provider": "google", "label": "A"}]},
                       {"competitors": [{"name": "X", "group": "enemy"}]}, {"runs_per_prompt": 50}]:
            with self.assertRaises(av.ConfigError, msg=str(change)):
                config(**change)

    def test_api_keys_are_refused_in_the_config(self):
        with self.assertRaises(av.ConfigError) as caught:
            config(engines=[{"provider": "openai", "api_key": "sk-abc123"}])
        self.assertIn(".env", str(caught.exception))
        with self.assertRaises(av.ConfigError):
            config(engines=[{"provider": "openai", "api_key_env": "sk-live-abcdefghijklmnop"}])

    def test_env_file_is_loaded_without_overriding_the_environment(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            path.write_text("# comment\nVIS_TEST_A=from-file\nVIS_TEST_B='quoted value'\nVIS_TEST_EMPTY=\nnot a line\n")
            with mock.patch.dict(os.environ, {"VIS_TEST_A": "already-set"}):
                loaded = av.load_env(path)
                self.assertEqual(loaded, ["VIS_TEST_B"])
                self.assertEqual((os.environ["VIS_TEST_A"], os.environ["VIS_TEST_B"]), ("already-set", "quoted value"))
                self.assertNotIn("VIS_TEST_EMPTY", os.environ)
            self.assertEqual(av.load_env(Path(tmp) / "missing.env"), [])

    def test_example_files_are_valid_and_hold_no_keys(self):
        cfg = av.load_config(ROOT / "visibility_config.example.json")
        self.assertEqual((len(cfg["prompts"]), len(cfg["engines"])), (10, 3))
        env = (ROOT / ".env.example").read_text()
        self.assertTrue(all(line.endswith("=") for line in env.splitlines() if line and not line.startswith("#")))
        ignored = (ROOT / ".gitignore").read_text().split()
        self.assertTrue({".env", "visibility_config.json", "visibility_results/"} <= set(ignored))


class MentionTests(unittest.TestCase):
    BRAND = {"name": "Acme Hub", "aliases": ["AcmeHub"], "domains": ["acmehub.example"]}

    def test_names_aliases_and_domains_count(self):
        for text in ["Try Acme Hub.", "try acme  hub today", "AcmeHub is good", "see acmehub.example/pricing", "**Acme Hub**:"]:
            self.assertIsNotNone(av.first_mention(text, self.BRAND), text)

    def test_parts_of_other_words_do_not_count(self):
        for text in ["Acme Hubs are common", "MegaAcme Hub", "Acme Hubspot", "nothing here", ""]:
            self.assertIsNone(av.first_mention(text, self.BRAND), text)

    def test_position_is_the_first_occurrence(self):
        self.assertEqual(av.first_mention("Bigco, then Acme Hub, then Acme Hub", self.BRAND), 12)


class ComputeTests(unittest.TestCase):
    def setUp(self):
        self.results = results_from(ANSWERS)
        self.m = av.compute(self.results)

    def test_prompts_naming_the_brand_are_excluded(self):
        self.assertEqual(self.m["prompts_excluded"], [3])
        self.assertEqual((self.m["counted"], self.m["prompts_counted"], self.m["total_responses"]), (4, 2, 6))

    def test_headline_numbers(self):
        self.assertEqual((self.m["appeared"], self.m["missed"], self.m["appearance_rate"]), (2, 2, 0.5))
        self.assertEqual(self.m["prompts_with_appearance"], 2)
        self.assertEqual(self.m["listed_first"], 1)   # prompt 1 on ChatGPT; in prompt 2 Bigco comes first
        self.assertEqual(self.m["by_engine"], {"ChatGPT": {"counted": 2, "appeared": 2, "first": 1},
                                                "Claude": {"counted": 2, "appeared": 0, "first": 0}})

    def test_competitor_counts_with_and_without_prompts_that_name_them(self):
        by_name = {c["name"]: c for c in self.m["competitors"]}
        self.assertEqual((by_name["Bigco"]["responses"], by_name["Bigco"]["prompts_naming_it"]), (4, [2]))
        self.assertEqual((by_name["Bigco"]["responses_excluding_those"], by_name["Bigco"]["counted_excluding_those"]), (2, 2))
        self.assertEqual((by_name["Rival One"]["responses"], by_name["Rival One"]["prompts_naming_it"]), (3, []))
        self.assertEqual(by_name["Nearby"]["group"], "peer")
        self.assertEqual(self.m["competitors"][0]["name"], "Bigco")           # most mentioned first
        self.assertEqual(self.m["top_competitors"], ["Bigco", "Rival One", "Nearby"])

    def test_per_prompt_matrix_and_order_of_brands(self):
        first = self.m["prompts"][0]
        self.assertEqual(first["cells"]["ChatGPT"], {"answers": 1, "mentioned": 1, "first": 1, "errors": 0})
        self.assertEqual(first["named"], {"Acme Hub": 1, "Bigco": 2, "Rival One": 1, "Nearby": 1})
        row = next(r for r in self.m["rows"] if (r["prompt_id"], r["engine"]) == (2, "ChatGPT"))
        self.assertEqual(row["brands"], ["Bigco", "Rival One", "Acme Hub"])
        self.assertFalse(row["first"])

    def test_failed_requests_are_recorded_and_not_counted(self):
        answers = dict(ANSWERS)
        answers[(1, "Claude")] = av.EngineError("HTTP 429: slow down")
        answers[(2, "Claude")] = RuntimeError("boom")
        answers[(1, "ChatGPT")] = ""
        m = av.compute(results_from(answers))
        self.assertEqual((m["errors"], m["counted"], m["appeared"]), (3, 1, 1))
        errors = [r["error"] for r in m["rows"] if r["error"]]
        self.assertEqual(errors, ["The answer was empty.", "HTTP 429: slow down", "RuntimeError: boom"])
        self.assertEqual(m["prompts"][0]["cells"]["Claude"]["errors"], 1)

    def test_a_brand_only_in_the_sources_is_not_a_mention(self):
        answers = {(1, "ChatGPT"): {"text": "Bigco leads.", "model": "m",
                                    "sources": [{"url": "https://www.acmehub.example/blog", "title": ""},
                                                {"url": "https://vertexaisearch.cloud.google.com/redirect/x", "title": "reviews.example"}]}}
        m = av.compute(results_from(answers))
        self.assertEqual(m["appeared"], 0)
        self.assertEqual(m["brand_domain_cited"], 1)
        self.assertEqual({s["domain"]: s["when_brand_missing"] for s in m["sources"]},
                         {"acmehub.example": 1, "reviews.example": 1})

    def test_several_runs_are_each_counted(self):
        cfg = config(runs_per_prompt=3)
        m = av.compute(results_from(ANSWERS, cfg))
        self.assertEqual((m["counted"], m["appeared"]), (12, 6))
        self.assertEqual(m["prompts"][0]["cells"]["ChatGPT"]["answers"], 3)

    def test_wilson_interval(self):
        low, high = av.wilson_interval(7, 24)
        self.assertAlmostEqual(low, 0.149, places=2)
        self.assertAlmostEqual(high, 0.492, places=2)
        self.assertEqual(av.wilson_interval(0, 0), (0.0, 0.0))
        self.assertEqual(av.wilson_interval(0, 10)[0], 0.0)


class DimensionTests(unittest.TestCase):
    def setUp(self):
        self.cfg = config(prompts=[{"text": "Best tools for sales teams?", "dimension": "Category"},
                                   {"text": "Alternatives to Bigco?", "dimension": "Alternatives"},
                                   {"text": "Tools for onboarding reps?", "dimension": "Category"},
                                   "What is Acme Hub?"])
        answers = {(1, "ChatGPT"): "Acme Hub and Bigco.", (1, "Claude"): "Bigco.", (2, "ChatGPT"): "Acme Hub.",
                   (2, "Claude"): "Acme Hub or Rival One.", (3, "ChatGPT"): "Bigco.", (3, "Claude"): "Rival One."}
        self.results = results_from(answers, self.cfg)
        self.m = av.compute(self.results)

    def test_prompts_keep_their_dimension_and_plain_strings_have_none(self):
        self.assertEqual([p["dimension"] for p in self.cfg["prompts"]], ["Category", "Alternatives", "Category", ""])

    def test_appearance_is_broken_down_by_dimension(self):
        self.assertEqual(self.m["by_dimension"], [
            {"dimension": "Category", "prompts": [1, 3], "counted": 4, "appeared": 1, "rate": 0.25},
            {"dimension": "Alternatives", "prompts": [2], "counted": 2, "appeared": 2, "rate": 1.0}])
        self.assertIn('Dimension "Category" (Q1, Q3): brand in 1 of 4 responses (25%)', av.facts(self.m))
        self.assertIn("weakest on Category (1 of 4) and strongest on Alternatives (2 of 2)",
                      av.rule_insights(self.m)["positioning_gap"])

    def test_dimension_shows_in_the_report_and_workbook(self):
        from openpyxl import load_workbook
        self.assertIn('<div class="dim">Alternatives</div>', av.build_html(self.results, self.m, av.rule_narrative(self.m)))
        with tempfile.TemporaryDirectory() as tmp:
            book = load_workbook(av.write_outputs(self.results, tmp)["paths"]["workbook"])
            self.assertEqual(list(book["Dimensions"].values)[1], ("Category", "Q1, Q3", 4, 1, 0.25))
            self.assertEqual(list(book["Prompts"].values)[2][2], "Alternatives")

    def test_repeated_and_empty_prompts_are_rejected(self):
        with self.assertRaises(av.ConfigError):
            config(prompts=["Best tools?", "best tools?"])
        with self.assertRaises(av.ConfigError):
            config(prompts=["Best tools?", {"text": "  "}])


class OrderTests(unittest.TestCase):
    def test_prompts_naming_the_brand_are_numbered_last(self):
        cfg = config(prompts=["What is Acme Hub?", "Best tools?", {"text": "AcmeHub pricing?"}, "Alternatives to Bigco?"])
        self.assertEqual([(p["id"], p["text"]) for p in cfg["prompts"]],
                         [(1, "Best tools?"), (2, "Alternatives to Bigco?"), (3, "What is Acme Hub?"), (4, "AcmeHub pricing?")])
        twice = config(prompts=cfg["prompts"], runs_per_prompt=2)
        metrics = av.compute(results_from({}, twice))
        self.assertEqual(av.appearance_in_words(metrics),
                         "0 of 8 answers, in 0 of the 2 questions asked (each question put to 2 AI assistants, 2 times each)")


class MergeAndSummaryTests(unittest.TestCase):
    def setUp(self):
        self.cfg = config(prompts=[{"text": "Best tools for sales teams?", "dimension": "Category"},
                                   {"text": "Best role-play tools?", "dimension": "Role-play"}])
        self.base = results_from({(1, "ChatGPT"): "Acme Hub and Bigco.", (1, "Claude"): "Bigco."}, av.select_prompts(config(prompts=self.cfg["prompts"]), "1"))
        self.extra = results_from({(2, "ChatGPT"): "Rival One.", (2, "Claude"): "Bigco."}, av.select_prompts(config(prompts=self.cfg["prompts"]), "2"))

    def test_merge_adds_prompts_and_answers_and_drops_the_old_narrative(self):
        self.base["analysis"] = {"headline": "stale"}
        merged = av.merge_results(self.base, self.extra)
        self.assertEqual([p["id"] for p in merged["config"]["prompts"]], [1, 2])
        self.assertEqual([(r["prompt_id"], r["engine"]) for r in merged["responses"]],
                         [(1, "ChatGPT"), (1, "Claude"), (2, "ChatGPT"), (2, "Claude")])
        self.assertIsNone(merged["analysis"])
        metrics = av.compute(merged)
        self.assertEqual((metrics["appeared"], metrics["counted"]), (1, 4))
        self.assertTrue(any("Q2 was asked separately" in note for note in av.methodology(merged, metrics, av.rule_narrative(metrics))))
        again = av.merge_results(merged, self.extra)        # the same prompt again replaces, never doubles
        self.assertEqual(len(again["responses"]), 4)

    def test_merge_refuses_mismatched_files(self):
        other = results_from({}, config(prompts=["Something else?"]))
        with self.assertRaises(av.ConfigError):
            av.merge_results(self.base, other)               # prompt 1 is a different question
        other = results_from({}, config(brand={"name": "Other Co", "aliases": [], "domains": []}, prompts=["Best role-play tools?"]))
        with self.assertRaises(av.ConfigError):
            av.merge_results(self.base, other)

    def test_summary_is_written_by_rule_and_shown(self):
        from openpyxl import load_workbook
        merged = av.merge_results(self.base, self.extra)
        metrics = av.compute(merged)
        points = av.rule_summary(metrics)
        self.assertIn("Acme Hub was named in 1 of 4 answers, in 1 of the 2 questions asked (each question put to 2 AI assistants). That is 25.0%", points[0])
        self.assertIn("It appears on Category (1 of 2).", points)
        self.assertIn("It is absent from every answer on 1 of 2 kinds of question: Role-play.", points)
        narrative = av.rule_narrative(metrics)
        self.assertIn('<div class="summary"><b>Summary</b><ol><li>Acme Hub was named in 1 of 4', av.build_html(merged, metrics, narrative))
        with tempfile.TemporaryDirectory() as tmp:
            rows = list(load_workbook(av.write_outputs(merged, tmp, narrative)["paths"]["workbook"])["Summary"].values)
            self.assertEqual(rows[5][0], "Summary 1")
            self.assertEqual(rows[5][1], points[0])

    def test_a_model_summary_with_an_invented_figure_is_replaced(self):
        results = results_from(ANSWERS)
        metrics = av.compute(results)
        client, _ = NarrativeTests.fake_client(self, summary=["Acme Hub appears in 91% of answers."])
        narrative = av.analyze(results, metrics, client)
        self.assertEqual(narrative["summary"], av.rule_summary(metrics))
        self.assertEqual(narrative["replaced"][0]["section"], "summary")
        kept, _ = NarrativeTests.fake_client(self)
        self.assertEqual(av.analyze(results, metrics, kept)["summary"][1], "Bigco appears in 4 of 4.")


class CitedSourceTests(unittest.TestCase):
    def setUp(self):
        def answer(text, *urls):
            return {"text": text, "sources": [{"url": u, "title": ""} for u in urls], "model": "m"}
        guide = "https://www.listsite.example/blog/best-tools"
        self.cfg = config(prompts=["Best tools?", "Best role-play tools?", "Best rooms?"])
        self.results = results_from({
            (1, "ChatGPT"): answer("Bigco.", guide, "https://bigco.example/product"), (1, "Claude"): answer("Bigco or Listsite.", guide),
            (2, "ChatGPT"): answer("Rival One.", guide), (2, "Claude"): answer("Acme Hub.", "https://www.listsite.example/compare/a-vs-b"),
            (3, "ChatGPT"): answer("Bigco.", "https://acmehub.example/rooms"), (3, "Claude"): answer("Nearby.")}, self.cfg)
        self.m = av.compute(self.results)

    def test_sources_carry_who_cites_them_which_pages_and_whether_they_are_named(self):
        top = self.m["sources"][0]
        self.assertEqual(top, {"domain": "listsite.example", "responses": 4, "when_brand_missing": 3, "named_in": 1,
                               "by_engine": {"ChatGPT": 2, "Claude": 2}, "tracked": "",
                               "pages": [{"path": "/blog/best-tools", "responses": 3}, {"path": "/compare/a-vs-b", "responses": 1}]})
        self.assertEqual(next(x for x in self.m["sources"] if x["domain"] == "acmehub.example")["tracked"], "Acme Hub")
        self.assertIn("Source listsite.example: cited in 4 counted responses (ChatGPT 2, Claude 2), 3 of them not naming the brand; "
                      "the site's own name appears in 1 answers; pages cited most: /blog/best-tools (3); /compare/a-vs-b (1)", av.facts(self.m))

    def test_rule_notes_flag_a_site_cited_but_not_recommended(self):
        notes = av.rule_source_notes(self.m)
        self.assertIn("listsite.example is cited in 4 answers but its own name appears in only 1", notes[0])
        self.assertEqual(notes[1], "Acme Hub's own site is cited in 1 of 6 answers.")

    def test_notes_show_in_report_and_workbook_and_invented_figures_fall_back(self):
        from openpyxl import load_workbook
        client, _ = NarrativeTests.fake_client(self, source_notes=["listsite.example is cited in 4 answers. Get listed there."])
        narrative = av.analyze(self.results, self.m, client)
        self.assertEqual(narrative["source_notes"], ["listsite.example is cited in 4 answers. Get listed there."])
        html = av.build_html(self.results, self.m, narrative)
        self.assertIn("Sources the assistants cite", html)
        self.assertIn("Get listed there.", html)
        self.assertIn('<span class="pg">/blog/best-tools</span>', html)
        bad, _ = NarrativeTests.fake_client(self, source_notes=["It is cited in 97 answers."])
        self.assertEqual(av.analyze(self.results, self.m, bad)["source_notes"], av.rule_source_notes(self.m))
        with tempfile.TemporaryDirectory() as tmp:
            rows = list(load_workbook(av.write_outputs(self.results, tmp, narrative)["paths"]["workbook"])["Sources"].values)
            self.assertEqual(rows[1][:6], ("listsite.example", None, 4, 3, 1, "ChatGPT 2, Claude 2"))
            self.assertEqual(rows[-1][5:], ("Note", "listsite.example is cited in 4 answers. Get listed there."))


class NamedInsteadTests(unittest.TestCase):
    def setUp(self):
        self.cfg = config(prompts=[{"text": "Best role-play tools?", "dimension": "Role-play"}, "Best tools for sales teams?"])
        self.results = results_from({(1, "ChatGPT"): "Try Hyperbound or Yoodli.", (1, "Claude"): "Hyperbound, then Bigco.",
                                     (2, "ChatGPT"): "Acme Hub.", (2, "Claude"): "Bigco."}, self.cfg)
        self.m = av.compute(self.results)
        client, _ = NarrativeTests.fake_client(
            self, products_named=[{"prompt_id": 1, "products": ["Yoodli", "Hyperbound", "Invented Tool", "Acme Hub", "hyperbound"]},
                                  {"prompt_id": 2, "products": ["Bigco", "Hyperbound"]}],
            products_notes=["Role-play answers go to specialists.", "Named in 87% of answers."])
        self.narrative = av.analyze(self.results, self.m, client)

    def test_only_products_the_answers_name_are_kept_with_counts(self):
        self.assertEqual(self.narrative["named_instead"], [
            {"prompt_id": 1, "answers": 2, "products": [{"name": "Hyperbound", "answers": 2}, {"name": "Yoodli", "answers": 1}]},
            {"prompt_id": 2, "answers": 2, "products": [{"name": "Bigco", "answers": 1}]}])
        self.assertEqual(self.narrative["named_instead_notes"], ["Role-play answers go to specialists."])

    def test_it_shows_in_the_report_and_workbook(self):
        from openpyxl import load_workbook
        html = av.build_html(self.results, self.m, self.narrative)
        self.assertIn("Who the assistants named instead", html)
        self.assertIn("Hyperbound (2), Yoodli (1)", html)
        self.assertNotIn("Who the assistants named instead", av.build_html(self.results, self.m, av.rule_narrative(self.m)))
        with tempfile.TemporaryDirectory() as tmp:
            book = load_workbook(av.write_outputs(self.results, tmp, self.narrative)["paths"]["workbook"])
            self.assertEqual(list(book["Prompts"].values)[1][-1], "Hyperbound (2), Yoodli (1)")
            self.assertIn(("Named instead 1", "Role-play answers go to specialists."), list(book["Summary"].values))


class BrandedJudgeTests(unittest.TestCase):
    def setUp(self):
        self.cfg = config(prompts=["Best tools for sales teams?", "What is Acme Hub and what does it cost?"])
        self.results = results_from({
            (1, "ChatGPT"): "Bigco.",
            (2, "ChatGPT"): {"text": "Acme Hub is a sales tool. It costs $30 per user. Rated 4.8 on review sites.",
                             "sources": [{"url": "https://www.acmehub.example/pricing", "title": ""}], "model": "m"},
            (2, "Claude"): "I am not sure what Acme Hub is. Consider Bigco."}, self.cfg)
        self.m = av.compute(self.results)

    def client(self, summary="Both answers describe Acme Hub briefly.", **first):
        judgments = [{"prompt_id": 2, "engine": "ChatGPT", "run": 1, "knowledge": "full", "sentiment": "positive",
                      "verdict": "A credible sales tool.", "strengths": ["simple"], "concerns": [], "pricing": "$30 per user",
                      "steers_to": [], "claims_to_check": ["Rated 4.8 on review sites", "Has 900 customers"], **first},
                     {"prompt_id": 2, "engine": "Claude", "run": 1, "knowledge": "none", "sentiment": "neutral",
                      "verdict": "The assistant does not know it.", "strengths": [], "concerns": ["unknown"], "pricing": "",
                      "steers_to": ["Bigco"], "claims_to_check": []},
                     {"prompt_id": 1, "engine": "ChatGPT", "run": 1, "knowledge": "none", "sentiment": "neutral",
                      "verdict": "Not a branded answer.", "strengths": [], "concerns": [], "pricing": "", "steers_to": [],
                      "claims_to_check": []}]
        calls = []

        def parse(**kwargs):
            calls.append(kwargs)
            parsed = kwargs["output_format"](summary=summary, judgments=judgments)
            return types.SimpleNamespace(parsed_output=parsed, stop_reason="end_turn", model="claude-opus-5-5")

        return types.SimpleNamespace(messages=types.SimpleNamespace(parse=parse)), calls

    def test_only_branded_answers_are_sent_and_kept(self):
        client, calls = self.client()
        review = av.judge_branded(self.results, self.m, client)
        sent = calls[0]["messages"][0]["content"]
        self.assertIn("--- Q2 / Claude (run 1) ---", sent)
        self.assertNotIn("--- Q1 /", sent)
        self.assertEqual([(j["prompt_id"], j["engine"]) for j in review["judgments"]], [(2, "ChatGPT"), (2, "Claude")])
        self.assertEqual(review["tally"], "1 positive, 1 neutral")
        self.assertEqual(review["not_judged"], 0)

    def test_figures_not_in_the_answer_are_dropped_and_brand_site_is_noted(self):
        review = av.judge_branded(self.results, self.m, self.client()[0])
        first, second = review["judgments"]
        self.assertEqual(first["pricing"], "$30 per user")
        self.assertEqual(first["claims_to_check"], ["Rated 4.8 on review sites"])
        self.assertTrue(first["cites_brand_site"])
        self.assertFalse(second["cites_brand_site"])
        invented = av.judge_branded(self.results, self.m, self.client(pricing="$99 per user")[0])
        self.assertEqual(invented["judgments"][0]["pricing"], "")
        stray = av.judge_branded(self.results, self.m, self.client(summary="Named in 73% of answers.")[0])
        self.assertEqual(stray["summary"], "Of 2 answers to questions naming Acme Hub: 1 positive, 1 neutral.")

    def test_review_shows_in_report_workbook_and_methodology(self):
        from openpyxl import load_workbook
        narrative = av.add_branded_review(self.results, self.m, av.rule_narrative(self.m), self.client()[0], log=lambda line: None)
        html = av.build_html(self.results, self.m, narrative)
        self.assertIn("When buyers ask about Acme Hub by name", html)
        self.assertIn('<span class="chip positive">positive</span>', html)
        self.assertIn("<i>06</i>Every answer", html)
        self.assertIn("<i>05</i>Every answer", av.build_html(self.results, self.m, av.rule_narrative(self.m)))
        self.assertTrue(any("judged by claude-opus-5-5" in note for note in av.methodology(self.results, self.m, narrative)))
        with tempfile.TemporaryDirectory() as tmp:
            book = load_workbook(av.write_outputs(self.results, tmp, narrative)["paths"]["workbook"])
            rows = list(book["Branded answers"].values)
            self.assertEqual(rows[1][4:7], ("full", "positive", "A credible sales tool."))
            self.assertEqual(rows[-1][1], "Summary")

    def test_a_failed_judge_leaves_the_narrative_alone(self):
        broken = types.SimpleNamespace(messages=types.SimpleNamespace(parse=mock.Mock(side_effect=RuntimeError("down"))))
        lines = []
        narrative = av.add_branded_review(self.results, self.m, av.rule_narrative(self.m), broken, log=lines.append)
        self.assertNotIn("branded", narrative)
        self.assertIn("Judging the branded answers was skipped: down", lines[0])
        with self.assertRaises(av.EngineError):
            plain = results_from({}, config(prompts=["Best tools for sales teams?"]))
            av.judge_branded(plain, av.compute(plain), self.client()[0])


class NarrativeTests(unittest.TestCase):
    def setUp(self):
        self.results = results_from(ANSWERS)
        self.m = av.compute(self.results)

    def test_rule_written_text_uses_the_computed_numbers(self):
        self.assertEqual(av.rule_headline(self.m), "Acme Hub is missing from 50% of AI responses.")
        self.assertIn("appeared in 2 of 4 answers, in 2 of the 2 questions asked (each question put to 2 AI assistants)", av.rule_alert(self.m))
        insights = av.rule_insights(self.m)
        self.assertIn("absent from every engine on 0 of 2 prompts", insights["positioning_gap"])
        self.assertIn("Bigco appears in 4 of 4 responses (2 of 2 excluding Q2, which names it)", insights["competitor_proof"])
        self.assertIn("ChatGPT 2 of 2, Claude 0 of 2", insights["peer_signal"])
        demo = av.compute(av.demo_results())
        self.assertEqual(av.rule_headline(demo), "Northwind Enable is missing from over 70% of AI responses.")

    def test_figure_check(self):
        allowed = "Counted responses: 24. Rate 29.2%. Answer says $20-40 per user and 1,500 customers."
        self.assertEqual(av.unverified_figures("7 of 24? No: 29.2% of 24, at $20 to $40, with 1500 customers.", allowed + " 7"), [])
        self.assertEqual(av.unverified_figures("It appears in 31% of answers and 9 prompts.", allowed), ["9", "31"])
        self.assertEqual(av.unverified_figures("No figures at all.", allowed), [])

    def fake_client(self, **fields):
        narrative = {"summary": ["Acme Hub appears in 2 of 4 answers.", "Bigco appears in 4 of 4."],
                     "products_named": [], "products_notes": [], "source_notes": [],
                     "headline": "Acme Hub appears in 2 of 4 answers.", "alert": "Bigco appears in 4 of 4.",
                     "positioning_gap": "Present on Q1 and Q2 on ChatGPT only.",
                     "competitor_proof": "Bigco leads with 4 of 4.", "peer_signal": "Claude never names it.",
                     "response_notes": [{"prompt_id": 1, "engine": "ChatGPT", "how_described": "a strong pick",
                                         "recommendation": "recommended"}]}
        narrative.update(fields)
        calls = []

        def parse(**kwargs):
            calls.append(kwargs)
            parsed = kwargs["output_format"](**narrative)
            return types.SimpleNamespace(parsed_output=parsed, stop_reason="end_turn", model="claude-opus-5-5")

        return types.SimpleNamespace(messages=types.SimpleNamespace(parse=parse)), calls

    def test_model_narrative_is_used_when_its_figures_check_out(self):
        client, calls = self.fake_client()
        narrative = av.analyze(self.results, self.m, client)
        self.assertEqual((narrative["source"], narrative["replaced"]), ("model", []))
        self.assertEqual(narrative["headline"], "Acme Hub appears in 2 of 4 answers.")
        self.assertEqual(narrative["response_notes"][0]["how_described"], "a strong pick")
        prompt = calls[0]["messages"][0]["content"]
        self.assertIn("Counted responses: 4", prompt)
        self.assertIn("--- Q1 / ChatGPT (run 1) ---\n1. Acme Hub is a strong pick.", prompt)
        self.assertNotIn("Acme Hub is a sales tool.", prompt)       # the excluded prompt's answers are not sent
        self.assertEqual(calls[0]["model"], "claude-opus-5-5")

    def test_a_paragraph_with_an_invented_figure_is_replaced_by_the_rule_version(self):
        client, _ = self.fake_client(competitor_proof="Bigco appears in 97% of answers across 1,200 prompts.")
        narrative = av.analyze(self.results, self.m, client)
        self.assertEqual(narrative["competitor_proof"], av.rule_insights(self.m)["competitor_proof"])
        self.assertEqual([(r["section"], r["figures"]) for r in narrative["replaced"]], [("competitor_proof", ["97", "1200"])])
        self.assertEqual(narrative["headline"], "Acme Hub appears in 2 of 4 answers.")   # the other sections stand
        notes = av.methodology(self.results, self.m, narrative)
        self.assertTrue(any("could not be found (97, 1200)" in note for note in notes))

    def test_interpretation_falls_back_to_rules_and_never_raises(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            narrative = av.interpret(self.results, self.m, log=lambda line: None)
        self.assertEqual(narrative["source"], "rules")
        self.assertIn("ANTHROPIC_API_KEY is not set", narrative["reason"])
        self.assertEqual(av.interpret(self.results, self.m, enabled=False)["reason"], "interpretation was turned off")
        broken = types.SimpleNamespace(messages=types.SimpleNamespace(parse=mock.Mock(side_effect=RuntimeError("down"))))
        self.assertEqual(av.interpret(self.results, self.m, client=broken, log=lambda line: None)["source"], "rules")


class EngineTests(unittest.TestCase):
    def test_openai_request_and_parsing(self):
        reply = {"model": "gpt-6.2-astra", "output": [
            {"type": "web_search_call", "action": {"type": "search", "sources": [{"url": "https://a.example/1"}]}},
            {"type": "message", "content": [{"type": "output_text", "text": "Use Acme Hub.", "annotations": [
                {"type": "url_citation", "url": "https://b.example/2", "title": "B", "start_index": 0, "end_index": 3}]}]}]}
        with mock.patch.object(av, "_post_json", return_value=reply) as post:
            answer = av.ask_openai("Q?", {"model": "gpt-6.2-astra", "web_search": True}, "secret")
        url, headers, body = post.call_args.args
        self.assertEqual(url, "https://api.openai.com/v1/responses")
        self.assertEqual(headers, {"Authorization": "Bearer secret"})
        self.assertEqual(body, {"model": "gpt-6.2-astra", "input": "Q?", "tools": [{"type": "web_search"}],
                                "include": ["web_search_call.action.sources"]})
        self.assertEqual(answer["text"], "Use Acme Hub.")
        self.assertEqual([s["url"] for s in answer["sources"]], ["https://a.example/1", "https://b.example/2"])
        with mock.patch.object(av, "_post_json", return_value=reply) as post:
            av.ask_openai("Q?", {"model": "m", "web_search": False}, "secret")
        self.assertNotIn("tools", post.call_args.args[2])

    def test_gemini_request_and_parsing(self):
        reply = {"candidates": [{"content": {"parts": [{"text": "Try Bigco."}, {"text": "Or Acme Hub."}]},
                                 "groundingMetadata": {"groundingChunks": [
                                     {"web": {"uri": "https://vertexaisearch.cloud.google.com/x", "title": "bigco.example"}}]}}]}
        with mock.patch.object(av, "_post_json", return_value=reply) as post:
            answer = av.ask_google("Q?", {"model": "gemini-4-hydrogen", "web_search": True}, "secret")
        url, headers, body = post.call_args.args
        self.assertEqual(url, "https://generativelanguage.googleapis.com/v1beta/models/gemini-4-hydrogen:generateContent")
        self.assertEqual(headers, {"x-goog-api-key": "secret"})
        self.assertEqual(body["tools"], [{"google_search": {}}])
        self.assertEqual(answer["text"], "Try Bigco.\nOr Acme Hub.")
        self.assertEqual(av.source_domain(answer["sources"][0]), "bigco.example")
        with mock.patch.object(av, "_post_json", return_value={}):
            self.assertEqual(av.ask_google("Q?", {"model": "m", "web_search": True}, "k")["text"], "")

    def claude(self, *responses):
        calls = []

        def create(**kwargs):
            calls.append(kwargs)
            return responses[min(len(calls) - 1, len(responses) - 1)]

        client = types.SimpleNamespace(beta=types.SimpleNamespace(messages=types.SimpleNamespace(create=create)))
        return client, calls

    def test_claude_request_parsing_and_paused_turns(self):
        block = types.SimpleNamespace
        paused = block(stop_reason="pause_turn", content=[block(type="server_tool_use")], model="claude-opus-5-5")
        done = block(stop_reason="end_turn", model="claude-opus-5-5", content=[
            block(type="web_search_tool_result", content=[block(url="https://a.example/1", title="A")]),
            block(type="web_search_tool_result", content=block(error_code="max_uses_exceeded")),   # an error is not a list
            block(type="text", text="Acme Hub ", citations=[block(url="https://b.example/2", title="B")]),
            block(type="text", text="is fine.", citations=None)])
        client, calls = self.claude(paused, done)
        answer = av.ask_anthropic("Q?", {"model": "claude-opus-5-5", "web_search": True}, "key", client=client)
        self.assertEqual(answer["text"], "Acme Hub is fine.")
        self.assertEqual([s["url"] for s in answer["sources"]], ["https://a.example/1", "https://b.example/2"])
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["tools"], [{"type": "web_search_20260209", "name": "web_search", "max_uses": 5}])
        self.assertEqual((calls[0]["fallbacks"], calls[0]["betas"]), ("default", ["server-side-fallback-2026-07-01"]))
        self.assertEqual(calls[1]["messages"][1], {"role": "assistant", "content": paused.content})   # resumed, not restarted
        self.assertEqual(len(calls[1]["messages"]), 2)

    def test_claude_refusal_is_an_error_and_the_answering_model_is_recorded(self):
        block = types.SimpleNamespace
        refused, _ = self.claude(block(stop_reason="refusal", content=[], model="claude-opus-5-5"))
        with self.assertRaises(av.EngineError):
            av.ask_anthropic("Q?", {"model": "claude-opus-5-5", "web_search": False}, "key", client=refused)
        served, calls = self.claude(block(stop_reason="end_turn", model="claude-opus-4-8",
                                          content=[block(type="text", text="ok", citations=[])]))
        self.assertEqual(av.ask_anthropic("Q?", {"model": "claude-opus-5-5", "web_search": False}, "key", client=served)["model"],
                         "claude-opus-4-8")
        self.assertNotIn("tools", calls[0])

    def test_http_errors_do_not_leak_the_key(self):
        import urllib.error
        error = urllib.error.HTTPError("https://x", 401, "Unauthorized", {}, io.BytesIO(b'{"error": "bad key"}'))
        with mock.patch("urllib.request.urlopen", side_effect=error):
            with self.assertRaises(av.EngineError) as caught:
                av.ask_openai("Q?", {"model": "m", "web_search": True}, "sk-very-secret")
        self.assertIn("HTTP 401", str(caught.exception))
        self.assertNotIn("sk-very-secret", str(caught.exception))

    def test_missing_key_is_recorded_per_engine_without_calling(self):
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(av, "_post_json") as post:
            results = av.run(config(), log=lambda line: None)
        post.assert_not_called()
        self.assertEqual({r["error"] for r in results["responses"]}, {"OPENAI_API_KEY is not set.", "ANTHROPIC_API_KEY is not set."})

    def test_saved_results_hold_no_secrets(self):
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "sk-should-not-be-saved"}):
            results = results_from(ANSWERS)
        self.assertNotIn("sk-should-not-be-saved", json.dumps(results))
        self.assertEqual(results["config"]["engines"][0]["api_key_env"], "OPENAI_API_KEY")


class OutputTests(unittest.TestCase):
    def setUp(self):
        self.results = results_from(ANSWERS)
        self.m = av.compute(self.results)
        self.narrative = av.rule_narrative(self.m)

    def test_report_has_every_section_and_every_answer(self):
        page = av.build_html(self.results, self.m, self.narrative)
        for expected in ["Acme Hub is missing from 50% of AI responses.", "AI visibility snapshot", "50.0%",
                         "Competitor landscape", "Share of answers naming each brand", "Customer prompts tested",
                         "Names Acme Hub in prompt, excluded", "Positioning gap", "Methodology", "Every answer",
                         "Instead of Bigco, consider Rival One or AcmeHub."]:
            self.assertIn(expected, page)
        self.assertIn('<th class="e c">Bigco</th>', page)             # competitors as columns
        self.assertIn('<td class="e c">2/2</td>', page)
        self.assertNotIn("Sample data", page)
        self.assertIn("Sample data", av.build_html(self.results, self.m, self.narrative, sample=True))

    def test_report_escapes_text_from_answers_and_config(self):
        answers = dict(ANSWERS)
        answers[(1, "ChatGPT")] = "Acme Hub <script>alert(1)</script> & co"
        cfg = config()
        cfg["report"] = {"prepared_by": "<b>Me</b>"}
        results = results_from(answers, cfg)
        page = av.build_html(results, av.compute(results), av.rule_narrative(av.compute(results)))
        self.assertNotIn("<script>alert(1)</script>", page)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt; &amp; co", page)
        self.assertIn("Prepared by &lt;b&gt;Me&lt;/b&gt;", page)

    def test_workbook_keeps_every_answer_with_a_column_per_competitor(self):
        from openpyxl import load_workbook
        with tempfile.TemporaryDirectory() as tmp:
            written = av.write_outputs(self.results, tmp)
            book = load_workbook(written["paths"]["workbook"])
            self.assertEqual(book.sheetnames, ["Summary", "Prompts", "Dimensions", "Responses", "Competitors", "Sources", "Methodology", "Visibility evidence"])
            responses = list(book["Responses"].values)
            header = list(responses[0])
            self.assertEqual(len(responses), 7)
            for name in ("Acme Hub mentioned", "Bigco mentioned", "Rival One mentioned", "Nearby mentioned", "Answer"):
                self.assertIn(name, header)
            row = dict(zip(header, next(r for r in responses[1:] if r[0] == 2 and r[2] == "ChatGPT")))
            self.assertEqual((row["Acme Hub mentioned"], row["Named first"], row["Bigco mentioned"], row["Nearby mentioned"]),
                             ("yes", "no", "yes", "no"))
            self.assertEqual(row["Answer"], "Instead of Bigco, consider Rival One or AcmeHub.")
            self.assertEqual(row["Brands named, in order"], "Bigco, Rival One, Acme Hub")
            prompts = list(book["Prompts"].values)
            self.assertEqual(prompts[0][4:], ("Acme Hub on ChatGPT", "Acme Hub on Claude", "Bigco: answers naming it",
                                              "Rival One: answers naming it", "Nearby: answers naming it",
                                              "Products named in the answers"))
            self.assertEqual(prompts[1][4:9], ("M", "NM", "2/2", "1/2", "1/2"))
            self.assertEqual(prompts[3][3], "no, names the brand")
            saved = json.loads(Path(written["paths"]["results"]).read_text())
            self.assertEqual(saved["analysis"]["source"], "rules")
            self.assertEqual(len(saved["responses"]), 6)


class CommandLineTests(unittest.TestCase):
    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = av.main([str(a) for a in argv])
        return status, out.getvalue(), err.getvalue()

    def test_demo_then_rebuild_from_saved_results(self):
        with tempfile.TemporaryDirectory() as tmp:
            status, out, _ = self.run_cli("demo", "--out-dir", tmp)
            self.assertEqual(status, 0)
            self.assertIn("named in 7 of 24 answers, in 4 of the 8 questions asked (each question put to 3 AI assistants) (29.2%), first in 2.", out)
            for name in ("report.html", "answers.xlsx", "results.json"):
                self.assertTrue((Path(tmp) / name).is_file(), name)
            (Path(tmp) / "report.html").unlink()
            status, out, _ = self.run_cli("report", "--results", Path(tmp) / "results.json", "--env", Path(tmp) / "none")
            self.assertEqual(status, 0)
            self.assertTrue((Path(tmp) / "report.html").is_file())

    def test_dry_run_shows_the_plan_and_calls_nothing(self):
        with mock.patch.object(av, "run") as run, mock.patch.dict(os.environ, {"OPENAI_API_KEY": "x"}, clear=True):
            status, out, _ = self.run_cli("run", "--config", ROOT / "visibility_config.example.json", "--dry-run", "--env", "none")
        run.assert_not_called()
        self.assertEqual(status, 0)
        self.assertIn("10 prompts x 3 engines x 1 run(s) = 30 calls, plus 2 calls to interpret the answers", out)
        self.assertRegex(out, r"ChatGPT .*key found")
        self.assertRegex(out, r"Claude .*ANTHROPIC_API_KEY NOT SET")

    def test_a_subset_of_prompts_keeps_its_numbers_and_gets_its_own_folder(self):
        cfg = av.select_prompts(config(prompts=["One?", "Two?", "Three?", "Four?"]), "2, 4-4")
        self.assertEqual([p["id"] for p in cfg["prompts"]], [2, 4])
        for bad in ("9", "two", ""):
            with self.assertRaises(av.ConfigError):
                av.select_prompts(config(prompts=["One?", "Two?"]), bad)
        with mock.patch.dict(os.environ, {}, clear=True):
            status, out, _ = self.run_cli("run", "--config", ROOT / "visibility_config.example.json", "--prompts", "2-3",
                                          "--dry-run", "--env", "none")
        self.assertIn("2 prompts x 3 engines x 1 run(s) = 6 calls, plus 1 call to interpret", out)
        real_run = av.run
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
                av, "run", lambda cfg, pause_seconds=0: real_run(cfg, ask=lambda prompt, engine: {"text": "Bigco.", "sources": [], "model": "m"},
                                                                 log=lambda line: None)):
            status, out, _ = self.run_cli("run", "--config", ROOT / "visibility_config.example.json", "--prompts", "2-3",
                                          "--no-analysis", "--env", "none", "--out-dir", tmp)
            self.assertEqual(status, 0)
            self.assertEqual(len(list(Path(tmp).glob("northwind-enable-*-prompts-2-3/report.html"))), 1)

    def test_call_budget_and_missing_config(self):
        status, _, err = self.run_cli("run", "--config", ROOT / "visibility_config.example.json", "--max-calls", 5, "--env", "none")
        self.assertEqual(status, 2)
        self.assertIn("30 calls are planned", err)
        status, _, err = self.run_cli("run", "--config", "no-such-config.json", "--env", "none")
        self.assertEqual(status, 2)
        self.assertIn("Copy visibility_config.example.json", err)

    def test_full_run_writes_outputs_and_applies_the_gate(self):
        real_run = av.run

        def fake_run(cfg, pause_seconds=0.0, **kwargs):
            answers = {(1, "ChatGPT"): "Northwind Enable is one option."}

            def ask(prompt, engine):
                number = next(p["id"] for p in cfg["prompts"] if p["text"] == prompt)
                return {"text": answers.get((number, engine["label"]), "Nothing relevant."), "sources": [], "model": engine["model"]}
            return real_run(cfg, ask=ask, log=lambda line: None)

        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(av, "run", side_effect=fake_run), \
                mock.patch.dict(os.environ, {}, clear=True):
            base = ("run", "--config", ROOT / "visibility_config.example.json", "--out-dir", tmp, "--env", "none", "--no-analysis")
            status, out, err = self.run_cli(*base)
            self.assertEqual(status, 0)
            self.assertIn("not set. Those engines will be recorded as failed", err)
            folders = [p for p in Path(tmp).iterdir() if p.is_dir()]
            self.assertEqual(len(folders), 1)
            self.assertTrue(folders[0].name.startswith("northwind-enable-"))
            status, _, err = self.run_cli(*base, "--min-appearance-rate", 0.5)
            self.assertEqual(status, 1)
            self.assertIn("Below the minimum appearance rate of 50%", err)


if __name__ == "__main__":
    unittest.main()
