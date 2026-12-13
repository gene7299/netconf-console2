"""Regression coverage for CONF 3.3.2 evidence and source selection."""

import unittest
from dataclasses import replace

from lxml import etree

from netconf_console.gui.events import NOTIFICATION_NS
from netconf_console.gui.model import EditError, NC
from netconf_console.gui.sync_inference import ConfStepDetector
from netconf_console.gui.sync_test import (
    ConfStep, Source, SyncStatus, SYNC_NS, parse_events, parse_status, subscription_rpc,
)


def status_reply(body):
    return f'<nc:rpc-reply xmlns:nc="{NC}"><nc:data><sync xmlns="{SYNC_NS}">{body}</sync></nc:data></nc:rpc-reply>'


class ConfSyncTests(unittest.TestCase):
    def test_select_first_port_with_expected_state(self):
        xml = status_reply("""
          <sync-status><sync-state>LOCKED</sync-state></sync-status>
          <ptp-status>
            <lock-state>LOCKED</lock-state>
            <sources><local-port-number>1</local-port-number><state>NOK</state><clock-class>248</clock-class></sources>
            <sources><local-port-number>2</local-port-number><state>PARENT</state><clock-class>6</clock-class></sources>
            <sources><local-port-number>3</local-port-number><state>PARENT</state><clock-class>7</clock-class></sources>
            <sources><local-port-number>4</local-port-number><state>DISABLED</state></sources>
          </ptp-status>
          <synce-status>
            <lock-state>LOCKED</lock-state>
            <sources><local-port-number>2</local-port-number><state>PARENT</state><quality-level>2</quality-level></sources>
          </synce-status>
        """)
        status = parse_status(xml)
        self.assertEqual(status.sync_state, "LOCKED")
        self.assertEqual(status.ptp_lock, "LOCKED")
        self.assertEqual(status.ptp_reference("PARENT"), ("2", "6"))
        self.assertEqual(status.ptp_reference("NOK"), ("1", "248"))
        self.assertEqual(status.ptp_reference("OK"), ("", "255"))
        self.assertEqual(status.ptp_reference("DISABLED"), ("4", "255"))
        self.assertEqual(status.synce_lock, "LOCKED")
        self.assertEqual(status.synce_sources[0].value, "2")

    def test_missing_status_does_not_become_observed_value(self):
        with self.assertRaises(EditError):
            parse_status(f'<rpc-reply xmlns="{NC}"><data/></rpc-reply>')
        status = parse_status(status_reply("<sync-status><sync-state>FREERUN</sync-state></sync-status>"))
        self.assertEqual(status.ptp_reference("DISABLED"), ("", ""))
        self.assertEqual(status.synce_sources, ())

    def test_status_expectations_differ_by_synce_mode(self):
        self.assertEqual(ConfStep(1).expected.clock_class, "255")
        self.assertEqual(ConfStep(3).expected.ptp_state, "PARENT")
        self.assertEqual(ConfStep(4).expected.ptp_state, "NOK")
        self.assertEqual(ConfStep(4, True).expected.synce_state, "PARENT")
        self.assertEqual(ConfStep(5, True).expected.synce_state, "NOK")
        self.assertEqual(ConfStep(7, True).expected.synce_state, "PARENT / OK")
        self.assertEqual(ConfStep(8).expected.sync_state, "LOCKED")
        self.assertIn("HOLDOVER → FREERUN", ConfStep(8, True).expected.sync_state)
        self.assertEqual(ConfStep(10, True).expected.ptp_state, "DISABLED")
        self.assertEqual(ConfStep(10, True).expected.synce_lock, "UNLOCKED")

    def test_subscription_and_receive_use_same_qualified_events(self):
        notification = f"{{{NOTIFICATION_NS}}}"
        rpc = subscription_rpc().rpc[0]
        self.assertEqual(rpc.tag, notification + "create-subscription")
        self.assertEqual(rpc.findtext(notification + "stream"), "NETCONF")
        branches = rpc.find(notification + "filter")
        self.assertEqual(branches.get("type"), "subtree")
        self.assertEqual([etree.QName(node).localname for node in branches],
                         ["synchronization-state-change", "ptp-state-change", "synce-state-change"])
        for node, field in zip(branches, ("sync-state", "ptp-state", "synce-state")):
            self.assertEqual(etree.QName(node).namespace, SYNC_NS)
            event_name = etree.QName(node).localname
            xml = (
                f'<notification xmlns="{NOTIFICATION_NS}"><eventTime>2026-12-12T12:00:00Z</eventTime>'
                f'<s:{event_name} xmlns:s="{SYNC_NS}"><s:{field}>LOCKED</s:{field}></s:{event_name}>'
                f'<{event_name} xmlns="urn:other"><{field}>WRONG</{field}></{event_name}>'
                '</notification>'
            )
            self.assertEqual(list(parse_events(xml)), [(event_name, "LOCKED", "2026-12-12T12:00:00Z")])


def dut_status(sync="LOCKED", *, ptp=("LOCKED", "PARENT", "6"),
               synce=("LOCKED", "PARENT", "2", "PRC"), synce_port="9"):
    ptp_lock, ptp_state, clock_class = ptp
    synce_lock, synce_state, ql, ssm = synce
    return SyncStatus(sync, ptp_lock, (Source("4", ptp_state, clock_class),),
                      synce_lock, (Source(synce_port, synce_state, ql, ssm),),
                      "G_8275_1", (6, 7), ("PRC", "SSU_A"))


class ConfStepDetectionTests(unittest.TestCase):
    def test_follows_observed_conf_sequence_with_synce(self):
        tracker = ConfStepDetector(synce=True)
        absent = dut_status("FREERUN", ptp=("UNLOCKED", "DISABLED", ""),
                            synce=("UNLOCKED", "DISABLED", "", ""))
        self.assertEqual(tracker.observe(absent).candidates, (1, 10))
        result = tracker.observe(dut_status())
        self.assertEqual(result.inferred, 2)
        self.assertIn(6, result.candidates)
        self.assertEqual(tracker.observe(dut_status(ptp=("LOCKED", "PARENT", "7"))).number, 3)
        rejected_ptp = ("UNLOCKED", "NOK", "248")
        self.assertEqual(tracker.observe(dut_status("HOLDOVER", ptp=rejected_ptp)).number, 4)
        rejected_synce = ("UNLOCKED", "NOK", "15", "DNU")
        self.assertEqual(tracker.observe(dut_status("FREERUN", ptp=rejected_ptp, synce=rejected_synce)).number, 5)
        self.assertEqual(tracker.observe(dut_status()).inferred, 6)
        self.assertEqual(tracker.observe(dut_status()).inferred, 6)
        accepted_lower = ("LOCKED", "OK", "4", "SSU_A")
        self.assertEqual(tracker.observe(dut_status(synce=accepted_lower)).number, 7)
        self.assertEqual(tracker.observe(dut_status(synce=rejected_synce)).number, 8)
        self.assertEqual(tracker.observe(dut_status()).inferred, 9)
        result = tracker.observe(absent)
        self.assertEqual(result.inferred, 10)
        self.assertEqual(result.ptp_reference(absent, synce=True), ("4", "255"))

    def test_identical_ptp_reads_keep_their_candidates(self):
        tracker = ConfStepDetector(synce=False)
        for _ in range(4):
            result = tracker.observe(dut_status())
            self.assertEqual(result.candidates, (2, 6, 7, 8, 9))
            self.assertIsNone(result.number)
            self.assertEqual(result.ptp_reference(dut_status(), synce=False), ("4", "6"))
        rejected = dut_status("HOLDOVER", ptp=("UNLOCKED", "NOK", "248"))
        self.assertEqual(tracker.observe(rejected).candidates, (4, 5))
        self.assertEqual(tracker.observe(dut_status()).inferred, 6)
        self.assertIsNone(tracker.observe(rejected).number)

    def test_missing_data_and_a_disabled_spare_port_do_not_imply_loss(self):
        tracker = ConfStepDetector(synce=False)
        status = dut_status("FREERUN", ptp=("UNLOCKED", "DISABLED", ""))
        self.assertEqual(tracker.observe(replace(status, ptp_sources=())).candidates, ())
        mixed_ports = replace(status, ptp_sources=(Source("4", "OK", "6"), Source("5", "DISABLED", "")))
        self.assertNotIn(10, tracker.observe(mixed_ports).candidates)
        self.assertEqual(ConfStepDetector(synce=True).observe(
            replace(dut_status(), synce_sources=())).candidates, ())

    def test_configured_classes_and_profile_are_applied(self):
        tracker = ConfStepDetector(synce=False)
        rejected = dut_status("HOLDOVER", ptp=("LOCKED", "NOK", "7"))
        self.assertEqual(tracker.observe(rejected).candidates, ())
        self.assertEqual(tracker.observe(replace(rejected, accepted_classes=(6,))).candidates, (4, 5))
        parent = dut_status(ptp=("LOCKED", "PARENT", "7"))
        self.assertEqual(tracker.observe(replace(parent, accepted_classes=(6,))).candidates, ())
        self.assertEqual(tracker.observe(replace(parent, ptp_profile="G_8275_2")).candidates, ())

    def test_synce_baseline_compares_only_compatible_sources(self):
        tracker = ConfStepDetector(synce=True)
        tracker.observe(dut_status(ptp=("LOCKED", "PARENT", "7")))
        changed_port = dut_status(synce=("LOCKED", "PARENT", "4", "SSU_A"), synce_port="10")
        self.assertEqual(tracker.observe(changed_port).candidates, (2, 6, 7, 9))
        changed_metadata = dut_status(synce=("LOCKED", "PARENT", "2", ""))
        self.assertIn(7, tracker.observe(changed_metadata).candidates)
        single_ql = replace(dut_status(), accepted_ssm=("PRC",))
        self.assertEqual(tracker.observe(single_ql).candidates, (2, 6, 9))

    def test_parse_current_and_legacy_acceptance_schema(self):
        for older in (False, True):
            entries = ("<accepted-clock-classes>7</accepted-clock-classes>" if older else
                       "<accepted-clock-classes><clock-classes>7</clock-classes></accepted-clock-classes>")
            status = parse_status(status_reply(
                f"<ptp-config><ptp-profile>G_8275_1</ptp-profile>{entries}</ptp-config>"
                "<synce-config><acceptance-list-of-ssm>PRC</acceptance-list-of-ssm></synce-config>"
                "<synce-status><sources><quality-level>2</quality-level><ssm-quality-level>PRC</ssm-quality-level>"
                "<enhanced-ssm-code>32</enhanced-ssm-code></sources></synce-status>"
            ))
            self.assertEqual(status.ptp_profile, "G_8275_1")
            self.assertEqual(status.accepted_classes, (7,))
            self.assertEqual(status.accepted_ssm, ("PRC",))
            self.assertEqual((status.synce_sources[0].value, status.synce_sources[0].ssm,
                              status.synce_sources[0].enhanced_ssm), ("2", "PRC", "32"))
