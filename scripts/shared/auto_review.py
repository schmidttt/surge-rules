"""Second opinion on generated rule changes, before notifications or PR creation."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from pathlib import Path

from shared import v2fly
from shared.v2fly import Rule, covered_by_any, domain_rule_covers, parse_surge_rules, rule_to_surge


# These are ceilings for a *verified* change, never replacements for the
# builders' first-pass thresholds, core checks or maximum build churn.
OUTPUTS = {
    "youtube": ("YouTube",), "tiktok": ("TikTok",), "bilibili": ("BiliBili",),
    "google": ("Google",), "ai": ("GoogleAI", "AI"), "game": ("Game", "GameCN"),
}
LIMITS = {
    "youtube": (20, 0.12), "tiktok": (5, 0.12), "bilibili": (5, 0.12),
    "google": (30, 0.04), "ai": (15, 0.08), "game": (15, 0.08),
}
RECHECKABLE = {
    "rules-removed", "addition-count-above-auto-merge-limit",
    "actual-change-ratio-above-auto-merge-limit",
}


class ManualReview(RuntimeError):
    """The change cannot be proved safe for this automatic path."""


def require(condition, message):
    if not condition:
        raise ManualReview(message)


def list_path(name):
    return f"rules/{name}/{name}.list"


def git(root, *args):
    return subprocess.check_output(
        ["git", *args], cwd=root, text=True, encoding="utf-8", stderr=subprocess.PIPE
    )


def overlaps(rule, other):
    return domain_rule_covers(rule, other) or domain_rule_covers(other, rule)


def service_switch(name, old, new, google):
    # Keep the host explicit. GoogleAI already uses the Google exit.
    # YouTube may narrow API hosts only, with Google fallback for children.
    if (old.value != new.value or old.kind == new.kind
            or not covered_by_any(Rule("domain", old.value), google)):
        return False
    host = old.value
    if name == "GoogleAI":
        return ((old.kind == "domain" and host.endswith(".googleapis.com"))
                or (old.kind == "full" and host.endswith(".google.dev")))
    return (
        name == "YouTube" and old.kind == "domain" and new.kind == "full"
        and host.endswith((".googleapis.com", ".l.google.com"))
        and "youtube" in host.split(".")[0]
    )


def check_delta(group, assessment, before, after, other):
    """Diff full tables per policy. Never pair a removal with a different table."""
    adds, drops, redundant, switches, fresh = [], [], [], [], []
    multiple = len(OUTPUTS[group]) > 1
    for name in OUTPUTS[group]:
        old, new = set(before[name]), set(after[name])
        require(old and new, "missing-baseline")
        added, removed, stable = new - old, old - new, old & new
        if name == "GameCN":
            require(not added and not removed, "direct-route-change")
        prefix = name + ":" if multiple else ""
        adds.extend(prefix + rule_to_surge(r) for r in added)
        drops.extend(prefix + rule_to_surge(r) for r in removed)
        paired = set()
        for rule in sorted(removed, key=lambda r: r.identity):
            if covered_by_any(rule, stable):
                redundant.append(prefix + rule_to_surge(rule))
                continue
            replacement = Rule("full" if rule.kind == "domain" else "domain", rule.value)
            require(replacement in added and service_switch(
                name, rule, replacement, other.get("Google", ())
            ), "unexplained-removal-or-scope-change")
            paired.add(replacement)
            switches.append(f"{name}:{rule.value}")
        for rule in sorted(added, key=lambda r: r.identity):
            if covered_by_any(rule, stable):
                redundant.append(prefix + rule_to_surge(rule))
                continue
            scope = Rule("domain", rule.value) if rule in paired else rule
            # A known Google fallback is expected for product-specific hosts.
            for target, entries in other.items():
                for entry in entries:
                    if not overlaps(scope, entry):
                        continue
                    if (name in {"YouTube", "GoogleAI"} and target == "Google"
                            and entry.kind == "domain"
                            and entry.value in {"google.com", "googleapis.com", "google.dev"}
                            and scope.value.endswith("." + entry.value)):
                        continue
                    raise ManualReview("cross-policy-overlap")
            if rule in paired:
                continue
            host = rule.value
            require("." in host and not re.fullmatch(
                r"(?:co|com|org|net|gov|edu|ac)\.[a-z]{2}", host
            ) and host not in {"amazonaws.com", "cloudfront.net", "github.io",
                                "akamaized.net", "googleusercontent.com", "workers.dev",
                                "pages.dev", "appspot.com", "azurewebsites.net"}, "broad-suffix")
            require(not (rule.kind == "domain" and any(
                domain_rule_covers(rule, entry) for entry in old
            )), "new-parent-suffix")
            fresh.append(prefix + rule_to_surge(rule))

    total = sum(map(len, before.values()))
    actual = len(adds) + len(drops)
    require(actual and assessment.get("actual_change_count", actual) == actual
            and assessment["baseline_rules"] == total
            and assessment["generated_rules"] == sum(map(len, after.values()))
            and assessment["added_count"] == len(adds) and assessment["removed_count"] == len(drops)
            and sorted(assessment["added"]) == sorted(adds)
            and sorted(assessment["removed"]) == sorted(drops)
            and assessment["actual_change_ratio"] == round(actual / total, 6), "delta-mismatch")
    count, ratio = LIMITS[group]
    effective = len(fresh) + len(switches)
    require(effective <= count and effective / total <= ratio, "verified-limit-exceeded")
    return {
        "covered_changes": sorted(redundant), "host_switches": sorted(switches),
        "new_rules": sorted(fresh), "effective_count": effective,
        "effective_ratio": round(effective / total, 6),
        "max_effective_count": count, "max_effective_ratio": ratio,
    }


def rebuild(root, group, tree, before):
    """Repeat the product transform and hard checks, disallowing manual overrides."""
    def patches(*keys):
        return [v2fly.parse_patch(root / "patches" / key / filename)
                for key in keys for filename in ("include.txt", "exclude.txt")]

    if group == "ai":
        from ai import build_ai_rules as ai
        ga, overseas, universe, domestic, _ = ai.build_rules(tree, *patches("googleai", "ai"))
        ai.validate_outputs(ga, overseas, universe, domestic, before["GoogleAI"], before["AI"], False)
        return {"GoogleAI": ga, "AI": overseas}
    if group == "game":
        from game import build_game_rules as game
        general, cn, _ = game.build_rules(tree, *patches("game", "gamecn"))
        game.validate_outputs(general, cn, before["Game"], before["GameCN"], False)
        return {"Game": general, "GameCN": cn}
    prior = {r.identity for r in before[OUTPUTS[group][0]]}
    if group == "google":
        from google import build_google_rules as google
        rules, _, _ = google.build_outputs(tree, *patches(group))
        google.validate_outputs(rules, prior, 0.10, False)
        return {"Google": rules}
    from media import build_media_rules as media
    config = media.PRODUCTS[group]
    rules, _, _ = media.build_product_rules(tree, config, *patches(group))
    media.validate_output(config, rules, prior, False)
    return {config.display_name: rules}


def check_evidence(previous, current):
    old, new = previous["verification"], current["verification"]
    for key in ("manual_review", "manual_review_count", "manual_review_fingerprint"):
        require(old[key] == new[key], "audit-changed")
    require(len(new["manual_review"]) == new["manual_review_count"], "audit-incomplete")
    identities = sorted(row["identity"] for row in new["manual_review"])
    fingerprint = hashlib.sha256("\n".join(identities).encode()).hexdigest()
    require(fingerprint == new["manual_review_fingerprint"], "audit-incomplete")


def verify(root, group, assessment):
    base = git(root, "rev-parse", "HEAD").strip()

    def previous(relative):
        return git(root, "show", f"{base}:{relative}")

    # A dirty patch must not validate itself through both builds.
    require(not git(root, "status", "--porcelain", "--", "patches", "references", "scripts"),
            "review-input-changed")
    # The checkout is still on main. Never take a baseline from a generated report.
    report_path = f"reports/{group}/{group}-report.json"
    report = json.loads((root / report_path).read_text(encoding="utf-8"))
    prior = json.loads(previous(report_path))
    check_evidence(prior, report)
    require(assessment["unsupported_changed"] is False
            and prior["unsupported_omitted"] == report["unsupported_omitted"], "syntax-changed")
    if group == "ai":
        old, current = prior["sukka_audit"], report["sukka_audit"]
        check_evidence(old, current)
        require(old["available"] and current["available"]
                and old["unsupported_types"] == current["unsupported_types"]
                and current["uncovered"] <= old["uncovered"], "audit-changed")
        source = report["source"]["v2fly"]
    elif group == "game":
        source = report["source"]
    else:
        audit = f"reports/{group}/reference-audit.json"
        check_evidence(json.loads(previous(audit)), json.loads((root / audit).read_text(encoding="utf-8")))
        source = report["v2fly"]
    require(source["repository"] == v2fly.V2FLY_REPOSITORY
            and re.fullmatch("[0-9a-f]{40}", source["commit"]), "unverified-source")
    meta = v2fly.SourceMetadata(source["repository"], source["requested_ref"],
                                source["commit"], source["committed_at"])
    names = OUTPUTS[group]
    before = {name: parse_surge_rules(previous(list_path(name))) for name in names}
    content = {name: (root / list_path(name)).read_bytes() for name in names}
    after = {name: parse_surge_rules(data.decode()) for name, data in content.items()}
    all_names = {name for outputs in OUTPUTS.values() for name in outputs} | {"GoogleCN"}
    other = {name: parse_surge_rules(previous(list_path(name))) for name in all_names - set(names)}
    proof = check_delta(group, assessment, before, after, other)

    # Re-fetch the exact public commit, never the moving default branch.
    tree = v2fly.download_v2fly_tree(meta)
    rebuilt = rebuild(root, group, tree, before)
    for name in names:
        expected = v2fly.render_rules(name, meta, rebuilt[name]).encode()
        require(content[name] == expected, "rebuild-mismatch")
    return {
        **proof, "base_sha": base, "source_sha": meta.commit,
        "output_sha256": {name: hashlib.sha256(data).hexdigest() for name, data in content.items()},
    }


def review(path: Path, assessment: dict) -> dict:
    """Only eligible first-pass findings may be discharged, all together."""
    path = path.resolve()
    group = path.parent.name
    reasons = assessment["reasons"]
    if (not reasons or not set(reasons) <= RECHECKABLE or group not in OUTPUTS
            or path.name != "change-assessment.json" or path.parent.parent.name != "reports"):
        return assessment
    record = {"initial_classification": assessment["classification"], "initial_reasons": reasons}
    result = {**assessment, "automatic_review": record}
    try:
        proof = verify(path.parents[2], group, assessment)
    except ManualReview as exc:
        record.update(decision="manual", reason=str(exc))
    except (OSError, subprocess.CalledProcessError, RuntimeError, ValueError,
            KeyError, TypeError, AttributeError) as exc:
        # Keep the original blocking reasons on malformed input or unavailable sources.
        print(f"Automatic review unavailable ({type(exc).__name__}), keeping review request")
        record.update(decision="manual", reason="verification-unavailable")
    else:
        record.update(proof, decision="verified")
        result.update(classification="low-risk", risk_level="low-risk",
                      auto_merge_eligible=True, reasons=[])
        # Keep the product's eligibility summary consistent with the final decision.
        if group in {"ai", "game"}:
            summary = path.with_name("review.md")
            text = summary.read_text(encoding="utf-8")
            summary.write_text(text.replace("自动结论：`review-required`", "自动结论：`low-risk`（自动复核通过）"),
                               encoding="utf-8")
        else:
            summary = path.with_name(f"{group}-report.json")
            data = json.loads(summary.read_text(encoding="utf-8"))
            data["safety"]["auto_merge_eligible"] = True
            summary.write_text(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True),
                               encoding="utf-8")
    return result
