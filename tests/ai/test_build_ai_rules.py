import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


PROJECT_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = PROJECT_ROOT / "scripts/ai/build_ai_rules.py"
FIXTURE_ROOT = Path(__file__).resolve().parent / "fixtures"
SPEC = importlib.util.spec_from_file_location("build_ai_rules", SCRIPT_PATH)
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)

from shared.v2fly import Rule, load_local_tree, parse_rule_token, render_rules
from validate_repository import ValidationError, validate_cross_outputs


def make_tree():
    return load_local_tree(FIXTURE_ROOT / "v2fly-data")


class BuildTests(unittest.TestCase):
    def test_google_and_non_google_ai_are_partitioned(self):
        google_ai, ai, _, domestic, report = MODULE.build_rules(
            make_tree(), [], [], [], []
        )
        google_ids = {rule.identity for rule in google_ai}
        ai_ids = {rule.identity for rule in ai}
        self.assertIn(("domain", "gemini.google.com"), google_ids)
        self.assertIn(("domain", "generativelanguage.googleapis.com"), google_ids)
        self.assertNotIn(("domain", "gemini.google.com"), ai_ids)
        self.assertIn(("domain", "openai.com"), ai_ids)
        self.assertIn(("domain", "claude.ai"), ai_ids)
        self.assertNotIn(("domain", "deepseek.com"), ai_ids)
        self.assertIn(("domain", "deepseek.com"), {rule.identity for rule in domestic})
        self.assertEqual(report["counts"]["google_partition_excluded"], 3)

    def test_unsupported_rule_is_report_only(self):
        _, ai, _, _, report = MODULE.build_rules(
            make_tree(), [], [], [], []
        )
        self.assertNotIn("unsupported-ai-keyword", {rule.value for rule in ai})
        self.assertEqual(len(report["unsupported_omitted"]), 1)
        self.assertEqual(
            report["unsupported_omitted"][0]["reason"],
            "unsupported-overseas-ai-keyword",
        )

    def test_patches_cannot_hide_google_overlap(self):
        google_ai, ai, google, domestic, _ = MODULE.build_rules(
            make_tree(),
            [],
            [],
            [Rule("domain", "google.com")],
            [],
        )
        with self.assertRaises(MODULE.BuildError):
            MODULE.validate_outputs(
                google_ai * 20,
                ai * 30,
                google,
                domestic,
                [],
                [],
                True,
            )

    def test_patches_cannot_add_domestic_ai(self):
        google_ai, ai, google, domestic, _ = MODULE.build_rules(
            make_tree(),
            [],
            [],
            [Rule("domain", "deepseek.com")],
            [],
        )
        with self.assertRaises(MODULE.BuildError):
            MODULE.validate_outputs(
                google_ai * 20,
                ai * 30,
                google,
                domestic,
                [],
                [],
                True,
            )

    def test_rendered_rule_file_has_no_trailing_newline(self):
        google_ai, _, _, _, _ = MODULE.build_rules(
            make_tree(), [], [], [], []
        )
        text = render_rules(
            "GoogleAI",
            MODULE.SourceMetadata("fixture", "local", "local", None),
            google_ai,
        )
        self.assertFalse(text.endswith("\n"))


class GoogleAIMigrationTests(unittest.TestCase):
    host = "generativelanguage.googleapis.com"

    def setUp(self):
        google_ai, self.ai, _, _, _ = MODULE.build_rules(make_tree(), [], [], [], [])
        self.base = [r for r in google_ai if r.value != self.host]
        self.suffix = Rule("domain", self.host)
        self.exact = parse_rule_token("full:" + self.host)

    def validate(self, rules, existing=()):
        with mock.patch.object(MODULE, "MINIMUM_GOOGLE_AI_RULES", 1), mock.patch.object(
            MODULE, "MINIMUM_AI_RULES", 1
        ):
            MODULE.validate_outputs(rules, self.ai, [], [], existing, self.ai, False)

    def validate_repository(self, rules):
        validate_cross_outputs({
            "rules/Game/Game.list": [],
            "rules/GameCN/GameCN.list": [],
            "rules/GoogleCN/GoogleCN.list": [],
            "rules/Google/Google.list": [],
            "rules/GoogleAI/GoogleAI.list": [MODULE.rule_to_surge(r) for r in rules],
            "rules/AI/AI.list": [MODULE.rule_to_surge(r) for r in self.ai],
        })

    def test_both_checks_accept_explicit_api_host_in_either_form(self):
        for rule in (self.exact, self.suffix):
            with self.subTest(kind=rule.kind):
                self.validate(self.base + [rule])
                self.validate_repository(self.base + [rule])

    def test_missing_api_host_or_parent_only_fails_both_checks(self):
        for extra in ([], [Rule("domain", "googleapis.com")]):
            with self.subTest(extra=extra):
                with self.assertRaisesRegex(MODULE.BuildError, self.host):
                    self.validate(self.base + extra)
                with self.assertRaisesRegex(ValidationError, self.host):
                    self.validate_repository(self.base + extra)

    def test_gemini_still_requires_suffix_coverage(self):
        rules = [self.exact, Rule("domain", "deepmind.com"), Rule("full", "gemini.google.com")]
        with self.assertRaisesRegex(MODULE.BuildError, "gemini.google.com"):
            self.validate(rules)
        with self.assertRaisesRegex(ValidationError, "gemini.google.com"):
            self.validate_repository(rules)

    def test_matching_scope_change_counts_once_for_build_but_still_needs_review(self):
        common = self.base + [Rule("domain", "example.org")]
        old = common + [self.suffix]
        new = common + [self.exact]
        self.validate(new, old)  # One changed host out of four, below 30%.
        assessment = MODULE.assess_change(
            new, self.ai, old, self.ai, [], set(), {"available": True, "uncovered": 0}, None
        )
        self.assertEqual(assessment["added"], ["GoogleAI:DOMAIN," + self.host])
        self.assertEqual(assessment["removed"], ["GoogleAI:DOMAIN-SUFFIX," + self.host])
        self.assertIn("rules-removed", assessment["reasons"])
        self.assertFalse(assessment["auto_merge_eligible"])

    def test_replacing_a_host_or_changing_too_many_still_fails(self):
        common = self.base + [self.exact]
        with self.assertRaisesRegex(MODULE.BuildError, "churn"):
            self.validate(
                common + [Rule("full", "new.org")], common + [Rule("full", "old.org")]
            )
        with self.assertRaisesRegex(MODULE.BuildError, "churn"):
            self.validate(common, self.base + [self.suffix])  # One out of three.


class AuditTests(unittest.TestCase):
    def test_sukka_is_comparison_only(self):
        google_ai, ai, _, _, _ = MODULE.build_rules(
            make_tree(), [], [], [], []
        )
        audit = MODULE.audit_sukka(
            (FIXTURE_ROOT / "Sukka-ai.conf").read_text(encoding="utf-8"),
            google_ai,
            ai,
        )
        self.assertEqual(audit["domain_rules"], 5)
        self.assertEqual(audit["covered_by_google_ai"], 2)
        self.assertEqual(audit["covered_by_ai"], 2)
        self.assertEqual(audit["raw_not_covered_by_output"], 1)
        self.assertEqual(audit["uncovered"], 0)
        self.assertEqual(
            audit["verification"]["decision_counts"]["single-reference-only"],
            1,
        )
        self.assertEqual(audit["unsupported_types"], {"URL-REGEX": 1})

    def test_unchanged_baseline_can_be_low_risk(self):
        google_ai, ai, _, _, report = MODULE.build_rules(
            make_tree(), [], [], [], []
        )
        unsupported = {
            "{}|{}|{}".format(
                item["source"], item["identity"], item["reason"]
            )
            for item in report["unsupported_omitted"]
        }
        assessment = MODULE.assess_change(
            google_ai,
            ai,
            google_ai,
            ai,
            report["unsupported_omitted"],
            unsupported,
            {
                "available": True,
                "domain_rules": 5,
                "uncovered": 1,
                "unsupported_types": {"URL-REGEX": 1},
            },
            {
                "available": True,
                "domain_rules": 5,
                "uncovered": 1,
                "unsupported_types": {"URL-REGEX": 1},
            },
        )
        self.assertTrue(assessment["auto_merge_eligible"])

    def test_increased_sukka_gap_requires_review(self):
        google_ai, ai, _, _, report = MODULE.build_rules(
            make_tree(), [], [], [], []
        )
        unsupported = {
            "{}|{}|{}".format(
                item["source"], item["identity"], item["reason"]
            )
            for item in report["unsupported_omitted"]
        }
        assessment = MODULE.assess_change(
            google_ai,
            ai,
            google_ai,
            ai,
            report["unsupported_omitted"],
            unsupported,
            {
                "available": True,
                "domain_rules": 6,
                "uncovered": 2,
                "unsupported_types": {"URL-REGEX": 1},
            },
            {
                "available": True,
                "domain_rules": 5,
                "uncovered": 1,
                "unsupported_types": {"URL-REGEX": 1},
            },
        )
        self.assertFalse(assessment["auto_merge_eligible"])
        self.assertIn("sukka-uncovered-count-increased", assessment["reasons"])

    def test_changed_manual_review_set_requires_review(self):
        google_ai, ai, _, _, report = MODULE.build_rules(
            make_tree(), [], [], [], []
        )
        unsupported = {
            "{}|{}|{}".format(
                item["source"], item["identity"], item["reason"]
            )
            for item in report["unsupported_omitted"]
        }
        current_audit = MODULE.audit_sukka(
            "DOMAIN-SUFFIX,current.example",
            google_ai,
            ai,
        )
        assessment = MODULE.assess_change(
            google_ai,
            ai,
            google_ai,
            ai,
            report["unsupported_omitted"],
            unsupported,
            current_audit,
            {
                "available": True,
                "domain_rules": 1,
                "uncovered": 0,
                "unsupported_types": {},
                "manual_review_fingerprint": "0" * 64,
            },
        )
        self.assertIn(
            "sukka-manual-review-set-changed",
            assessment["reasons"],
        )


class IntegrationTests(unittest.TestCase):
    def test_local_build_writes_all_outputs(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            with mock.patch.object(MODULE, "MINIMUM_GOOGLE_AI_RULES", 1), mock.patch.object(
                MODULE, "MINIMUM_AI_RULES", 1
            ):
                result = MODULE.main(
                    [
                        "--source-dir",
                        str(FIXTURE_ROOT / "v2fly-data"),
                        "--sukka-file",
                        str(FIXTURE_ROOT / "Sukka-ai.conf"),
                        "--project-root",
                        str(root),
                        "--allow-large-change",
                    ]
                )
            self.assertEqual(result, 0)
            expected = [
                root / "rules/GoogleAI/GoogleAI.list",
                root / "rules/AI/AI.list",
                root / "reports/ai/ai-report.json",
                root / "reports/ai/change-assessment.json",
                root / "reports/ai/review.md",
            ]
            for path in expected:
                self.assertTrue(path.is_file(), path)
                self.assertFalse(path.read_bytes().endswith(b"\n"), path)
            report = json.loads(
                (root / "reports/ai/ai-report.json").read_text(encoding="utf-8")
            )
            self.assertTrue(report["policy"]["v2fly_is_only_generation_source"])
            self.assertTrue(report["policy"]["sukka_is_audit_only"])


if __name__ == "__main__":
    unittest.main()
