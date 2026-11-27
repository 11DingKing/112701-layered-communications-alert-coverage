"""验收服务的行为验证：规则启用、覆盖、去重和换版决策。"""
import json
from pathlib import Path
import tempfile
import unittest

from acceptance import (
    AcceptanceError,
    Registry,
    assess_coverage,
    audit_event,
    audit_region,
    can_enable,
    current_rule,
    deduplicate,
    effective_revision,
    historical_alerts,
    migration_readiness,
    receive_receipt,
    rollout_decisions,
    submit_approval,
    unknown_samples,
)
from records_view import load_sources

RECORDS = Path(__file__).with_name("records")


def build(policy=None, deployment=None, coverage=None):
    return Registry({"policy": policy or [], "deployment": deployment or [],
                     "coverage": coverage or []})


RULE_OLD = {"id": "old", "applies": ["a"], "unit": "device",
            "protected": ["observations"], "scope": "current"}
RULE_NEW = {"id": "new", "applies": ["a"], "unit": "service",
            "protected": ["observations", "metadata"], "scope": "migration"}


class ActivationTests(unittest.TestCase):
    def test_approval_alone_does_not_enable_new_rule(self):
        registry = build(policy=[RULE_OLD, RULE_NEW,
                                 {"id": "ap", "region": "a", "revision": "new",
                                  "state": "submitted"}])
        self.assertEqual(current_rule(registry, "a")["revision"], "old")
        self.assertEqual(current_rule(registry, "a")["basis"], "existing")

    def test_queued_receipt_does_not_enable_new_rule(self):
        registry = build(
            policy=[RULE_OLD, RULE_NEW,
                    {"id": "ap", "region": "a", "revision": "new",
                     "state": "confirmed"}],
            deployment=[{"id": "ack", "region": "a", "revision": "new",
                         "accepted": True, "effective": None}])
        self.assertIsNone(effective_revision(registry, "a"))
        self.assertEqual(current_rule(registry, "a")["revision"], "old")

    def test_verified_effective_receipt_enables_new_rule(self):
        registry = build(
            policy=[RULE_OLD, RULE_NEW,
                    {"id": "ap", "region": "a", "revision": "new",
                     "state": "confirmed"}],
            deployment=[{"id": "ack", "region": "a", "revision": "new",
                         "effective": 30}])
        self.assertEqual(current_rule(registry, "a")["revision"], "new")
        self.assertEqual(current_rule(registry, "a")["basis"], "effective")

    def test_receipt_without_verified_approval_is_ignored(self):
        registry = build(
            policy=[RULE_OLD, RULE_NEW],
            deployment=[{"id": "ack", "region": "a", "revision": "new",
                         "effective": 30}])
        self.assertEqual(current_rule(registry, "a")["revision"], "old")

    def test_submit_confirm_and_receive_flow(self):
        registry = build(policy=[RULE_OLD, RULE_NEW])
        submit_approval(registry, "a", "new")
        self.assertEqual(current_rule(registry, "a")["revision"], "old")
        receive_receipt(registry, "a", "new", 30)
        self.assertEqual(current_rule(registry, "a")["revision"], "old")
        from acceptance import confirm_approval
        confirm_approval(registry, "a", "new")
        self.assertEqual(current_rule(registry, "a")["revision"], "new")

    def test_receipt_for_uncovered_region_is_rejected(self):
        registry = build(policy=[RULE_OLD, RULE_NEW])
        with self.assertRaises(AcceptanceError):
            receive_receipt(registry, "b", "new", 30)

    def test_confirmed_approval_without_receipt_keeps_old(self):
        registry = build(policy=[RULE_OLD, RULE_NEW,
                                 {"id": "ap", "region": "a", "revision": "new",
                                  "state": "confirmed"}],
                         deployment=[{"id": "ack", "region": "a", "revision": "new",
                                      "accepted": False, "effective": None}])
        self.assertEqual(current_rule(registry, "a")["revision"], "old")


class HistoricalBasisTests(unittest.TestCase):
    def test_issued_alert_keeps_old_basis_after_switch(self):
        registry = build(
            policy=[RULE_OLD, RULE_NEW,
                    {"id": "ap", "region": "a", "revision": "new",
                     "state": "confirmed"}],
            deployment=[{"id": "ack", "region": "a", "revision": "new",
                         "effective": 30},
                        {"id": "old-alert", "region": "a", "event": "e1",
                         "revision": "old", "scope": "observations",
                         "interval": [10, 15], "recorded": 15}])
        alerts = {row["id"]: row for row in historical_alerts(registry)}
        self.assertEqual(alerts["old-alert"]["revision"], "old")
        self.assertEqual(alerts["old-alert"]["unit"], "device")

    def test_late_record_does_not_take_new_rule_name(self):
        registry = build(
            policy=[RULE_OLD, RULE_NEW,
                    {"id": "ap", "region": "a", "revision": "new",
                     "state": "confirmed"}],
            deployment=[{"id": "ack", "region": "a", "revision": "new",
                         "effective": 30}],
            coverage=[{"id": "late", "region": "a", "service": "observations",
                       "event": "e1", "interval": [20, 25], "action": "confirm",
                       "received": 60}])
        alerts = {row["id"]: row for row in historical_alerts(registry)}
        self.assertEqual(alerts["late"]["revision"], "old")

    def test_undated_record_without_revision_keeps_unknown_basis(self):
        registry = build(policy=[RULE_OLD, RULE_NEW],
                         coverage=[{"id": "bare", "region": "a",
                                    "service": "observations", "event": "e1",
                                    "action": "confirm"}])
        alerts = {row["id"]: row for row in historical_alerts(registry)}
        self.assertIsNone(alerts["bare"]["revision"])


class CoverageTests(unittest.TestCase):
    def test_absent_records_are_not_treated_as_normal(self):
        registry = build(policy=[RULE_OLD])
        report = assess_coverage(registry, "a", "observations")
        self.assertFalse(report["observable"])
        self.assertEqual(report["state"], "not-observed")
        self.assertEqual(unknown_samples(registry, "a", "observations")[0]["reason"],
                         "collection-missing")

    def test_unknown_reasons_are_distinguishable(self):
        coverage = []
        for index, reason in enumerate(
                ("device-not-emitted", "collection-missing", "awaiting-confirmation")):
            coverage.append({"id": f"u{index}", "region": "a",
                             "service": "observations",
                             "interval": [index * 10, index * 10 + 5],
                             "cover": "unknown", "reason": reason})
        registry = build(policy=[RULE_OLD], coverage=coverage)
        samples = unknown_samples(registry, "a", "observations")
        self.assertEqual({sample["reason"] for sample in samples},
                         {"device-not-emitted", "collection-missing",
                          "awaiting-confirmation"})

    def test_unlabelled_unknown_is_not_confirmed(self):
        registry = build(policy=[RULE_OLD],
                         coverage=[{"id": "u", "region": "a",
                                    "service": "observations",
                                    "interval": [0, 5], "cover": "unknown"}])
        assessment = assess_coverage(registry, "a", "observations")
        self.assertFalse(assessment["observable"])
        self.assertEqual(unknown_samples(registry, "a", "observations")[0]["reason"],
                         "awaiting-confirmation")

    def test_late_record_can_confirm_previously_unknown_segment(self):
        registry = build(
            policy=[RULE_OLD],
            coverage=[{"id": "gap", "region": "a", "service": "observations",
                       "interval": [0, 10], "cover": "unknown",
                       "reason": "awaiting-confirmation"},
                      {"id": "late", "region": "a", "service": "observations",
                       "interval": [0, 10], "cover": "full", "received": 40}])
        self.assertTrue(assess_coverage(registry, "a", "observations")["observable"])

    def test_late_unknown_does_not_erase_confirmed_coverage(self):
        registry = build(
            policy=[RULE_OLD],
            coverage=[{"id": "known", "region": "a", "service": "observations",
                       "interval": [0, 10], "cover": "full", "received": 10},
                      {"id": "gap", "region": "a", "service": "observations",
                       "interval": [0, 10], "cover": "unknown",
                       "reason": "collection-missing", "received": 50}])
        self.assertTrue(assess_coverage(registry, "a", "observations")["observable"])

    def test_gap_inside_event_window_is_reported(self):
        registry = build(
            policy=[RULE_OLD],
            coverage=[{"id": "gap", "region": "a", "service": "observations",
                       "interval": [20, 30], "cover": "unknown",
                       "reason": "collection-missing"}],
            deployment=[{"id": "alert", "region": "a", "event": "e1",
                         "revision": "old", "scope": "observations",
                         "interval": [20, 30]}])
        event = audit_event(registry, "a", "e1")
        self.assertFalse(event["scopes"][0]["confirmed"])
        self.assertEqual(event["scopes"][0]["reason"], "collection-missing")


class DedupTests(unittest.TestCase):
    def _registry(self, deployment):
        return build(policy=[RULE_OLD], deployment=deployment)

    def test_joint_copy_is_counted_once(self):
        registry = self._registry([
            {"id": "county", "region": "a", "event": "e1", "revision": "old",
             "scope": "observations", "interval": [20, 25], "detected": "dev-1"},
            {"id": "joint", "region": "joint", "event": "e1", "revision": "old",
             "scope": "observations", "interval": [20, 25], "detected": "dev-1"}])
        result = deduplicate(registry)
        self.assertEqual(result["event_count"], 1)
        self.assertIn("joint", result["duplicate_ids"])
        self.assertIn("county", result["retained_ids"])

    def test_basis_conflict_is_not_deduped(self):
        registry = build(
            policy=[RULE_OLD, RULE_NEW],
            deployment=[
                {"id": "county", "region": "a", "event": "e1", "revision": "old",
                 "scope": "observations", "interval": [20, 25]},
                {"id": "joint", "region": "joint", "event": "e1", "revision": "new",
                 "scope": "observations", "interval": [20, 25]}])
        result = deduplicate(registry)
        self.assertEqual(result["event_count"], 1)
        self.assertNotIn("joint", result["duplicate_ids"])
        self.assertEqual(len(result["retained_ids"]), 2)

    def test_different_device_is_not_deduped(self):
        registry = self._registry([
            {"id": "one", "region": "a", "event": "e1", "revision": "old",
             "scope": "observations", "interval": [20, 25], "detected": "dev-1"},
            {"id": "two", "region": "joint", "event": "e1", "revision": "old",
             "scope": "observations", "interval": [20, 25], "detected": "dev-2"}])
        result = deduplicate(registry)
        self.assertNotIn("two", result["duplicate_ids"])
        self.assertEqual(result["event_count"], 1)

    def test_complementary_segments_survive_but_count_once(self):
        registry = self._registry([
            {"id": "head", "region": "a", "event": "e1", "revision": "old",
             "scope": "observations", "interval": [20, 22], "detected": "dev-1"},
            {"id": "tail", "region": "joint", "event": "e1", "revision": "old",
             "scope": "observations", "interval": [24, 27], "detected": "dev-1"}])
        result = deduplicate(registry)
        self.assertEqual(result["event_count"], 1)
        self.assertEqual(set(result["retained_ids"]), {"head", "tail"})
        self.assertEqual(result["unlinked"][0]["reason"], "complementary-segment")

    def test_duplicate_without_trusted_link_is_kept(self):
        registry = self._registry([
            {"id": "county", "region": "a", "event": "e1", "revision": "old",
             "scope": "observations", "interval": [20, 25]},
            {"id": "other", "region": "a", "event": "e1", "revision": "old",
             "scope": "observations", "interval": [20, 25]}])
        result = deduplicate(registry)
        self.assertNotIn("other", result["duplicate_ids"])
        self.assertEqual(result["event_count"], 1)


class RolloutTests(unittest.TestCase):
    def _registry(self, coverage):
        return build(
            policy=[RULE_OLD, RULE_NEW],
            coverage=coverage,
            deployment=[
                {"id": "old-alert", "region": "a", "event": "e1",
                 "revision": "old", "scope": "observations",
                 "interval": [20, 25]},
                {"id": "meta-alert", "region": "a", "event": "e1",
                 "revision": "new", "scope": "metadata",
                 "interval": [20, 25]}])

    def test_lost_observation_holds_next_batch_with_maintenance_hint(self):
        registry = self._registry([
            {"id": "obs", "region": "a", "service": "observations",
             "interval": [20, 25], "cover": "unknown",
             "reason": "device-not-emitted"},
            {"id": "meta", "region": "a", "service": "metadata",
             "interval": [20, 25], "cover": "full"}])
        readiness = migration_readiness(registry, "a", "new")
        self.assertFalse(readiness["ready"])
        decisions = rollout_decisions(registry)
        hold = [row for row in decisions if row["region"] == "a"][0]
        self.assertEqual(hold["decision"], "hold")
        self.assertEqual(hold["next_batch"], "held")
        hints = {item["scope"]: item for item in hold["maintenance"]}
        self.assertIn("设备", hints["observations"]["hint"])

    def test_other_service_with_valid_records_is_still_audited(self):
        registry = self._registry([
            {"id": "obs", "region": "a", "service": "observations",
             "interval": [20, 25], "cover": "unknown",
             "reason": "device-not-emitted"},
            {"id": "meta", "region": "a", "service": "metadata",
             "interval": [20, 25], "cover": "full"}])
        report = audit_region(registry, "a")
        self.assertTrue(report["coverage"]["metadata"]["observable"])
        self.assertEqual([hold["service"] for hold in report["holds"]],
                         ["observations"])
        self.assertFalse(report["coverage"]["metadata"]["state"] == "not-observed")

    def test_ready_region_is_apply(self):
        registry = self._registry([
            {"id": "obs", "region": "a", "service": "observations",
             "interval": [20, 25], "cover": "full"},
            {"id": "meta", "region": "a", "service": "metadata",
             "interval": [20, 25], "cover": "full"}])
        self.assertTrue(migration_readiness(registry, "a", "new")["ready"])
        self.assertEqual(can_enable(registry, "a", "new")["decision"], "apply")

    def test_unknown_sample_blocks_readiness(self):
        registry = self._registry([
            {"id": "obs", "region": "a", "service": "observations",
             "interval": [20, 25], "cover": "full"},
            {"id": "meta", "region": "a", "service": "metadata",
             "interval": [20, 25], "cover": "unknown",
             "reason": "collection-missing"}])
        readiness = migration_readiness(registry, "a", "new")
        blocked = {row["scope"]: row for row in readiness["scopes"]}
        self.assertFalse(blocked["metadata"]["satisfied"])
        self.assertEqual(blocked["metadata"]["reason"], "collection-missing")


class SampleRecordTests(unittest.TestCase):
    def test_sample_records_report_expected_shape(self):
        registry = Registry(load_sources(RECORDS))
        self.assertEqual(current_rule(registry, "a")["revision"], "rule-new")
        self.assertEqual(current_rule(registry, "b")["revision"], "rule-old")
        dedup = deduplicate(registry)
        self.assertEqual(dedup["event_count"], 1)
        self.assertIn("duplicate-1", dedup["duplicate_ids"])
        alerts = {row["id"]: row for row in historical_alerts(registry)}
        self.assertEqual(alerts["historical-b"]["revision"], "rule-old")
        self.assertEqual(alerts["duplicate-1"]["revision"], "rule-old")
        rollout = {row["region"]: row for row in rollout_decisions(registry)}
        self.assertEqual(rollout["b"]["decision"], "hold")
        self.assertEqual(rollout["b"]["next_batch"], "held")

    def test_sample_region_b_keeps_old_rule_after_queued_ack(self):
        registry = Registry(load_sources(RECORDS))
        self.assertIsNone(effective_revision(registry, "b"))
        audit = audit_region(registry, "b")
        self.assertEqual(audit["current"]["revision"], "rule-old")
        self.assertTrue(any(sample["reason"] == "awaiting-confirmation"
                            for sample in audit["unknown_samples"]))

    def test_region_a_metadata_absence_is_not_normal(self):
        registry = Registry(load_sources(RECORDS))
        report = audit_region(registry, "a")
        self.assertFalse(report["coverage"]["metadata"]["observable"])
        self.assertIn("metadata", {hold["service"] for hold in report["holds"]})


if __name__ == "__main__":
    unittest.main()
