"""Offline replays of the second pass and its handoff to the merge guard."""

import hashlib
import io
import json
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from media import build_media_rules as media
from shared import auto_review as review, merge_low_risk, notify_review, risk_policy, v2fly
from shared.v2fly import Rule, SourceMetadata, render_rules


def suffix(name):
    return Rule("domain", name)


def exact(name):
    return Rule("full", name)


class CoverageTests(unittest.TestCase):
    def delta(self, removed=(), added=(), stable=(), others=None, group="tiktok"):
        name = review.OUTPUTS[group][0]
        common = [suffix(f"host{x}.example") for x in range(100)] + list(stable)
        old = {name: common + list(removed)}
        new = {name: common + list(added)}
        assessment = {
            "added": list(map(v2fly.rule_to_surge, added)),
            "removed": list(map(v2fly.rule_to_surge, removed)),
            "added_count": len(added), "removed_count": len(removed),
            "baseline_rules": len(old[name]), "generated_rules": len(new[name]),
            "actual_change_ratio": round((len(added) + len(removed)) / len(old[name]), 6),
        }
        return review.check_delta(group, assessment, old, new, others or {})

    def test_redundant_child_can_disappear_only_under_a_stable_suffix(self):
        changes = self.delta([suffix("ads.tiktok.com")], stable=[suffix("tiktok.com")])
        self.assertEqual(changes["effective_count"], 0)
        for parent in (exact("tiktok.com"), suffix("iktok.com")):
            with self.assertRaises(review.ManualReview):
                self.delta([suffix("ads.tiktok.com")], stable=[parent])

    def test_real_loss_rename_and_different_table_are_not_coverage(self):
        for added in ([], [suffix("bytedance.example")], [exact("byteoversea.com")]):
            with self.assertRaises(review.ManualReview):
                self.delta([suffix("byteoversea.com")], added, others={"Game": [suffix("byteoversea.com")]})

    def test_shared_google_host_requires_specific_scope_and_fallback(self):
        api = "generativelanguage.googleapis.com"
        self.assertTrue(review.service_switch("GoogleAI", suffix(api), exact(api), [suffix("googleapis.com")]))
        self.assertFalse(review.service_switch("GoogleAI", suffix(api), exact(api), [exact(api)]))
        self.assertFalse(review.service_switch("AI", suffix(api), exact(api), [suffix("googleapis.com")]))
        self.assertFalse(review.service_switch("GoogleAI", exact(api), suffix(api), [suffix("googleapis.com")]))
        self.assertTrue(review.service_switch("GoogleAI", exact("ai.google.dev"),
                                              suffix("ai.google.dev"), [suffix("google.dev")]))

    def test_direct_changes_are_ineligible(self):
        with self.assertRaisesRegex(review.ManualReview, "direct-route"):
            review.check_delta("game", {}, {"Game": [suffix("a.net")], "GameCN": [suffix("a.cn")]},
                               {"Game": [suffix("a.net")], "GameCN": [suffix("b.cn")]}, {})
        self.assertNotIn("googlecn", review.OUTPUTS)

    def test_cross_policy_and_broad_additions_stop(self):
        for host in ("com", "co.uk", "cloudfront.net", "example.org", "child.example.org"):
            with self.subTest(host=host), self.assertRaises(review.ManualReview):
                self.delta(added=[suffix(host)], others={"GoogleCN": [suffix("example.org")]})
        with self.assertRaisesRegex(review.ManualReview, "new-parent"):
            self.delta(added=[suffix("example.org")], stable=[exact("one.example.org")])

    def test_second_ceiling_remains_bounded(self):
        with self.assertRaisesRegex(review.ManualReview, "limit"):
            self.delta(added=[suffix(f"site{i}.example") for i in range(6)])

    def test_unknown_or_audit_reasons_never_try_to_clear_removal(self):
        for reason in ("future-risk", "reference-manual-review-set-changed",
                       "unsupported-rule-set-changed", "sukka-audit-unavailable",
                       "initial-baseline-requires-review", "new-unresolved-candidates"):
            assessment = {"reasons": ["rules-removed", reason], "auto_merge_eligible": False}
            with patch.object(review, "verify") as verify:
                self.assertIs(review.review(Path("reports/tiktok/change-assessment.json"),
                                            assessment), assessment)
                verify.assert_not_called()


class ReplayTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = SourceMetadata(v2fly.V2FLY_REPOSITORY, "master", "a" * 40, "2026-12-29T02:19:03Z")
        self.evidence = {"verification": {"manual_review": [], "manual_review_count": 0,
                                          "manual_review_fingerprint": hashlib.sha256(b"").hexdigest()}}
        for outputs in [*review.OUTPUTS.values(), ("GoogleCN",)]:
            for name in outputs:
                self.write(review.list_path(name), "DOMAIN-SUFFIX,unrelated.example")
        self.write(review.list_path("Google"), "DOMAIN-SUFFIX,google.com\nDOMAIN-SUFFIX,googleapis.com")
        self.git("init", "-q")

    def git(self, *args):
        return subprocess.check_output(["git", "-c", "user.name=Test", "-c",
                                         "user.email=test@localhost", *args], cwd=self.root, text=True).strip()

    def write(self, name, content):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")
        return path

    def prepare(self, group="tiktok"):
        cfg = media.PRODUCTS[group]
        name = cfg.display_name
        if group == "youtube":
            hosts = ["wide-youtube.l.google.com", "youtube-ui.l.google.com", "youtube.googleapis.com",
                     "youtubeembeddedplayer.googleapis.com", "youtubei.googleapis.com"]
            removed = list(map(suffix, hosts))
            added = [*map(exact, hosts), exact("jnn-pa.googleapis.com"),
                     *(suffix(f"youtube.{i}.example") for i in range(14))]
            baseline = 179
        else:
            removed = []
            added = [suffix(f"{h}.tiktok.com") for h in ("ads-api", "ads-sg", "ads", "analytics-sg")]
            baseline = 44
        common = list(map(suffix, cfg.core_suffixes))
        common += [suffix(f"test{i}.example") for i in range(baseline - len(removed) - len(common))]
        before, after = common + removed, v2fly.dedupe_rules(common + added)
        self.output = self.write(review.list_path(name), render_rules(name, self.source, before))
        for filename in ("include", "exclude"):
            self.write(f"patches/{group}/{filename}.txt", "")
        self.audit = self.write(f"reports/{group}/reference-audit.json", self.evidence)
        self.report = self.write(f"reports/{group}/{group}-report.json", {
            **self.evidence, "unsupported_omitted": [], "v2fly": vars(self.source),
            "safety": {"auto_merge_eligible": False},
        })
        self.git("add", ".")
        self.git("commit", "-qm", "baseline")
        self.base = self.git("rev-parse", "HEAD")
        self.output.write_text(render_rules(name, self.source, after), encoding="utf-8")
        raw = media.assess_change(cfg, after, {r.identity for r in before}, [], {"unsupported_omitted": []},
                                  0, self.evidence, self.evidence["verification"]["manual_review_fingerprint"])
        self.path = self.write(f"reports/{group}/change-assessment.json", raw)
        data = "\n".join(f"{r.kind}:{r.value}" for r in after)
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
            for key, content in (("google", "google.com"), (group, data)):
                member = tarfile.TarInfo("source/data/" + key)
                member.size = len(content.encode())
                archive.addfile(member, io.BytesIO(content.encode()))
        mock = patch.object(v2fly, "http_get", return_value=buffer.getvalue())
        self.download = mock.start()
        self.addCleanup(mock.stop)

    def normalize(self):
        risk_policy.normalize_file(self.path)
        return json.loads(self.path.read_text())

    def test_840_rebuilds_at_pinned_sha_without_notifying(self):
        self.prepare()
        data = self.normalize()
        self.assertEqual(data["classification"], "low-risk")
        self.assertTrue(data["auto_merge_eligible"])
        self.assertEqual(data["added_count"], 4)
        self.assertEqual(data["automatic_review"]["initial_classification"], "medium-risk")
        self.assertEqual(data["automatic_review"]["effective_count"], 0)
        self.assertEqual(data["automatic_review"]["decision"], "verified")
        self.assertTrue(json.loads(self.report.read_text())["safety"]["auto_merge_eligible"])
        self.assertTrue(self.download.call_args.args[0].endswith("/" + self.source.commit))
        self.assertEqual(notify_review.notify("o/r", 1, "owner", "TikTok", data, [], "guide",
                                             lambda *_: self.fail("unexpected notification")), "skipped-low-risk")

    def test_832_keeps_original_signal_and_binds_merge_to_reviewed_bytes(self):
        self.prepare("youtube")
        self.normalize()
        data = merge_low_risk.load_assessment(self.path)
        proof = data["automatic_review"]
        self.assertEqual(proof["initial_classification"], "high-risk")
        self.assertIn("rules-removed", proof["initial_reasons"])
        self.assertEqual((len(proof["host_switches"]), len(proof["new_rules"])), (5, 15))
        merge_low_risk.verify_review_outputs(self.path, proof, self.base)
        with self.assertRaises(merge_low_risk.AutoMergeError):
            merge_low_risk.verify_review_outputs(self.path, proof, "changed")
        self.output.write_text("DOMAIN,changed.example")
        with self.assertRaises(merge_low_risk.AutoMergeError):
            merge_low_risk.verify_review_outputs(self.path, proof, self.base)

    def test_no_fallback_keeps_high_risk(self):
        self.prepare("youtube")
        # Use a new baseline without any Google fallback coverage.
        self.write(review.list_path("Google"), "DOMAIN,google.com")
        self.git("add", "rules/Google")
        self.git("commit", "-qm", "no fallback")
        self.assertEqual(self.normalize()["classification"], "high-risk")
        self.download.assert_not_called()

    def test_byte_mismatch_retains_review(self):
        self.prepare()
        self.output.write_text(self.output.read_text().replace("Ruleset", "Changed"))
        data = self.normalize()
        self.assertFalse(data["auto_merge_eligible"])
        self.assertEqual(data["automatic_review"]["reason"], "rebuild-mismatch")
        with self.assertRaises(merge_low_risk.AutoMergeError):
            merge_low_risk.load_assessment(self.path)

    def test_unavailable_source_still_notifies(self):
        self.prepare()
        self.download.side_effect = v2fly.BuildError("offline")
        data = self.normalize()
        self.assertEqual(data["classification"], "medium-risk")
        self.assertEqual(data["automatic_review"]["decision"], "manual")
        self.assertIn("自动复核未通过", notify_review.render_comment(
            "TikTok", "owner", data, "key", "o/r", "guide", False))

    def test_tampered_assessment_is_not_evidence(self):
        self.prepare()
        data = json.loads(self.path.read_text())
        data["added_count"] = 1
        self.path.write_text(json.dumps(data))
        self.assertEqual(self.normalize()["automatic_review"]["reason"], "delta-mismatch")
        self.download.assert_not_called()

    def test_changed_reference_evidence_blocks_reclassification(self):
        self.prepare()
        self.evidence["verification"]["manual_review_count"] = 1
        self.audit.write_text(json.dumps(self.evidence))
        self.assertFalse(self.normalize()["auto_merge_eligible"])
        self.download.assert_not_called()

    def test_verified_change_requires_successful_ci_on_the_exact_head(self):
        self.prepare("youtube")
        self.normalize()
        branch = "automation/youtube-rules-sync"
        head = "b" * 40

        def run(args):
            calls.append(args)
            if args[:2] == ["pr", "view"]:
                return json.dumps({"isDraft": False, "state": "OPEN", "baseRefName": "main",
                                   "headRefName": branch, "headRefOid": head})
            if args[:2] == ["api", "--paginate"]:
                return "rules/YouTube/YouTube.list"
            if args[1].endswith("git/ref/heads/main"):
                return self.base
            if "actions/workflows" in args[1]:
                return json.dumps({"workflow_runs": [{"head_sha": head, "id": 1,
                                                      "status": "completed", "conclusion": outcome}]})
            if args[:2] in (["pr", "checks"], ["pr", "merge"]):
                return ""
            self.fail(str(args))

        def execute():
            return merge_low_risk.validate_and_merge(
                "o/r", "https://github.com/o/r/pull/1", self.path, "validate-repository.yml",
                ["rules/YouTube", "reports/youtube"], branch, head, self.base, run, lambda _: None,
            )

        calls = []
        outcome = "failure"
        with self.assertRaisesRegex(merge_low_risk.AutoMergeError, "concluded with failure"):
            execute()
        self.assertFalse(any(c[:2] == ["pr", "merge"] for c in calls))
        outcome = "success"
        self.assertEqual(execute(), head)
        self.assertEqual(calls[-1][:2], ["pr", "merge"])
        self.assertEqual(calls[-1][-2:], ["--match-head-commit", head])

    def test_deletion_without_proof_cannot_enter_merge(self):
        self.prepare("youtube")
        data = self.normalize()
        del data["automatic_review"]
        self.path.write_text(json.dumps(data))
        with self.assertRaisesRegex(merge_low_risk.AutoMergeError, "verified review"):
            merge_low_risk.load_assessment(self.path)

    def test_direct_subdomain_overrides_google_fallback(self):
        self.prepare("youtube")
        self.write(review.list_path("GoogleCN"), "DOMAIN,sub.youtubei.googleapis.com")
        self.git("add", "rules/GoogleCN")
        self.git("commit", "-qm", "direct subdomain")
        self.assertEqual(self.normalize()["automatic_review"]["reason"], "cross-policy-overlap")
        self.download.assert_not_called()

    def test_clean_rebuild_still_enforces_core_rules(self):
        self.prepare()
        self.output.write_text(self.output.read_text().replace("DOMAIN-SUFFIX,tiktok.com\n", ""))
        with self.assertRaisesRegex(media.BuildError, "Core"):
            tree = v2fly.parse_source_files({"tiktok": [f"domain:h{i}.example" for i in range(40)]})
            review.rebuild(self.root, "tiktok", tree, {"TikTok": v2fly.load_existing_rules(self.output)})

    def test_wrong_source_never_downloaded(self):
        self.prepare()
        data = json.loads(self.report.read_text())
        data["v2fly"]["repository"] = "other/repo"
        self.report.write_text(json.dumps(data))
        self.assertFalse(self.normalize()["auto_merge_eligible"])
        self.download.assert_not_called()


if __name__ == "__main__":
    unittest.main()
