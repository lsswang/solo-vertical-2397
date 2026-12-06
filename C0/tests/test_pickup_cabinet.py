"""Tests for shift readback and the exact-specimen pickup cabinet."""

import json
import sys
import unittest
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import run_pickup_review as drill  # noqa: E402
from rehearsal_ledger.model import PENDING, REFUND  # noqa: E402
from rehearsal_ledger.orchestrate import (  # noqa: E402
    Teller,
    account_x,
    build_drill_archive,
    handover,
)
from rehearsal_ledger.pickup import (  # noqa: E402
    EVENT_DELIVERY_EXECUTED,
    EVENT_DENIED,
    EVENT_RELEASED,
    ConveyorBelt,
    PickupCabinet,
    PickupClearanceIssuer,
    ProxyAuthorization,
    SpecimenRegistration,
    WatchSpec,
    WrongSpecimenError,
    verify_clearance,
)

MODEL = "Chronos-2397"
ORIG = "SN-2397-0012"
OTHER = "SN-2397-0014"


def closed_teller():
    archive = build_drill_archive()
    teller = Teller(archive)
    teller.trust_latest("B1")
    account = account_x()
    decision = teller.query(
        account, (11, 13), ["B1"], "2026-12-06T07:45:00Z", target_seq=12
    )
    return teller, account, decision


def pending_teller():
    archive = build_drill_archive()
    teller = Teller(archive)
    teller.trust_latest("B1")
    archive.withhold("B1", 12)
    account = account_x()
    decision = teller.query(
        account, (11, 13), ["B1"], "2026-12-06T07:50:00Z", target_seq=12
    )
    return teller, account, decision


def registration(serial=ORIG, workorder="WO-X"):
    return SpecimenRegistration(
        registration_id=f"REG-{serial}",
        workorder=workorder,
        serial=serial,
        model=MODEL,
        reason="test registration still needs late-count supplementation",
    )


def certificate_for(teller, serial=ORIG, workorder="WO-X", target_seq=12):
    issuer = PickupClearanceIssuer(teller)
    return issuer.issue(
        cert_id=f"PC-{serial}",
        issued_at="2026-12-06T08:15:00Z",
        workorder=workorder,
        specimen_serial=serial,
        specimen_model=MODEL,
        registration=registration(serial, workorder),
        target_seq=target_seq,
    )


def cabinet_with_two_same_type():
    cabinet = PickupCabinet("TEST-CAB")
    cabinet.add_slot("L-01")
    cabinet.add_slot("TRAY-OTHER")
    cabinet.attach_conveyor(ConveyorBelt("BELT-TEST"), at="2026-12-06T08:00:00Z")
    cabinet.add_item(
        WatchSpec(MODEL, ORIG, "WO-X", "bob", settlement_units=6),
        at="2026-12-06T07:35:00Z",
        slot_id="L-01",
        sealed=True,
    )
    cabinet.add_item(
        WatchSpec(MODEL, OTHER, "WO-OTHER-14", "dana", settlement_units=6),
        at="2026-12-06T07:42:00Z",
        slot_id="TRAY-OTHER",
        sealed=True,
        label_workorder="WO-X",
    )
    cabinet.mark_prepared(OTHER, at="2026-12-06T07:43:00Z")
    return cabinet


class ShiftReadbackTests(unittest.TestCase):
    def test_completed_result_is_findable_after_handover(self):
        day, account, issued = closed_teller()
        night = handover(day)
        lookup = night.closed_result("WO-X")
        self.assertIs(lookup, issued)
        self.assertEqual(lookup.status, REFUND)
        self.assertIs(lookup.payment, issued.payment)
        self.assertEqual(len(account.payment_receipts), 1)
        # The old regression helper uses the same combined lookup.
        from rehearsal_ledger.orchestrate import answer_after_close

        self.assertIs(answer_after_close(night, "WO-X"), issued)

    def test_pending_request_remains_continuable_after_handover(self):
        day, _, pending = pending_teller()
        night = handover(day)
        self.assertIs(night.pending("WO-X"), pending)
        self.assertEqual(night.readback("WO-X").status, PENDING)
        self.assertEqual(pending.missing, ((12, 12),))


class ClearanceCertificateTests(unittest.TestCase):
    def test_certificate_verifies_and_binds_exact_serial(self):
        teller, _, decision = closed_teller()
        cert = certificate_for(teller)
        ok, errors = verify_clearance(cert, teller.trusted())
        self.assertTrue(ok, errors)
        self.assertEqual(cert.decision_status, REFUND)
        self.assertEqual(cert.amount_units, decision.amount_units)
        self.assertEqual(cert.specimen_serial, ORIG)
        self.assertIn("supplementation", cert.registration.reason)

    def test_tampered_certificate_hash_fails(self):
        teller, _, _ = closed_teller()
        cert = certificate_for(teller)
        tampered = replace(cert, amount_units=99)
        ok, errors = verify_clearance(tampered, teller.trusted())
        self.assertFalse(ok)
        self.assertTrue(any("hash" in error for error in errors))

    def test_certificate_cannot_bind_unrelated_archive_sequence(self):
        teller, _, _ = closed_teller()
        with self.assertRaises(Exception):
            certificate_for(teller, target_seq=11)

    def test_pending_order_cannot_issue_completion_prerequisite(self):
        teller, _, _ = pending_teller()
        with self.assertRaises(Exception):
            certificate_for(teller)


class ExactSpecimenReleaseTests(unittest.TestCase):
    def test_same_model_same_amount_other_serial_is_rejected(self):
        teller, _, _ = closed_teller()
        cert = certificate_for(teller)
        cabinet = cabinet_with_two_same_type()
        check = cabinet.inventory_check("CHECK-1", at="2026-12-06T10:00:00Z")

        with self.assertRaises(WrongSpecimenError):
            cabinet.sign_release(
                cert,
                OTHER,
                at="2026-12-06T10:00:00Z",
                actor="clerk",
                check_id=check.check_id,
                trusted_headers=teller.trusted(),
            )

        denial = [e for e in cabinet.log.events if e.kind == EVENT_DENIED][-1]
        self.assertEqual(denial.details["reason"], "serial_mismatch")
        self.assertTrue(denial.details["model_match"])
        self.assertTrue(denial.details["same_settlement_amount"])
        self.assertEqual(cabinet.items[ORIG].state, "stored")
        self.assertEqual(cabinet.items[OTHER].state, "ready_at_pickup")
        self.assertEqual(cabinet.slots["L-01"].occupant_serial, ORIG)

    def test_self_pickup_after_day_check_changes_state_and_is_idempotent(self):
        teller, _, _ = closed_teller()
        cert = certificate_for(teller)
        cabinet = cabinet_with_two_same_type()
        check = cabinet.inventory_check("CHECK-DAY", at="2026-12-06T10:00:00Z")

        receipt = cabinet.sign_release(
            cert,
            ORIG,
            at="2026-12-06T10:00:00Z",
            actor="bob",
            check_id=check.check_id,
            release_id="REL-1",
            trusted_headers=teller.trusted(),
        )
        self.assertEqual(receipt.serial, ORIG)
        self.assertEqual(receipt.actor_role, "applicant")
        self.assertEqual(cabinet.items[ORIG].state, "released")
        self.assertIsNone(cabinet.slots["L-01"].occupant_serial)
        self.assertEqual(len([e for e in cabinet.log.events if e.kind == EVENT_RELEASED]), 1)

        again = cabinet.sign_release(
            cert,
            ORIG,
            at="2026-12-06T10:05:00Z",
            actor="bob",
            check_id=check.check_id,
            trusted_headers=teller.trusted(),
        )
        self.assertIs(again, receipt)
        self.assertEqual(len(cabinet.releases), 1)
        self.assertTrue(cabinet.verify_event_chain())

    def test_proxy_window_and_agent_are_enforced(self):
        teller, _, _ = closed_teller()
        cert = certificate_for(teller)
        cabinet = cabinet_with_two_same_type()
        check = cabinet.inventory_check("CHECK-PROXY", at="2026-12-06T10:00:00Z")
        cabinet.register_proxy(
            ProxyAuthorization(
                proxy_id="PROXY-EXPIRED",
                workorder="WO-X",
                principal="bob",
                agent="mia",
                valid_from="2026-12-01T00:00:00Z",
                expires_at="2026-12-05T00:00:00Z",
                authorized_serials=(ORIG,),
            ),
            at="2026-12-06T08:00:00Z",
        )
        with self.assertRaises(Exception):
            cabinet.sign_release(
                cert, ORIG, at="2026-12-06T10:00:00Z", actor="mia",
                proxy_id="PROXY-EXPIRED", check_id=check.check_id,
                trusted_headers=teller.trusted(),
            )

        cabinet.register_proxy(
            ProxyAuthorization(
                proxy_id="PROXY-VALID",
                workorder="WO-X",
                principal="bob",
                agent="mia",
                valid_from="2026-12-06T00:00:00Z",
                expires_at="2026-12-07T12:00:00Z",
                authorized_serials=(ORIG,),
            ),
            at="2026-12-06T08:00:00Z",
        )
        receipt = cabinet.sign_release(
            cert, ORIG, at="2026-12-06T10:00:00Z", actor="mia",
            proxy_id="PROXY-VALID", check_id=check.check_id,
            trusted_headers=teller.trusted(),
        )
        self.assertEqual(receipt.actor_role, "proxy")
        self.assertEqual(receipt.recipient, "bob")

    def test_pickup_check_must_be_from_pickup_day(self):
        teller, _, _ = closed_teller()
        cert = certificate_for(teller)
        cabinet = cabinet_with_two_same_type()
        old_check = cabinet.inventory_check("CHECK-OLD", at="2026-12-05T10:00:00Z")
        with self.assertRaises(Exception):
            cabinet.sign_release(
                cert, ORIG, at="2026-12-06T10:00:00Z", actor="bob",
                check_id=old_check.check_id, trusted_headers=teller.trusted(),
            )


class CorrectionRemediationAndConveyorTests(unittest.TestCase):
    def test_shift_handover_records_the_one_preserved_sealed_slot(self):
        cabinet = cabinet_with_two_same_type()
        handover = cabinet.handover_shift(
            "CAB-HO-1",
            at="2026-12-06T08:08:00Z",
            from_shift="early",
            to_shift="second",
            preserved_slot_ids=("L-01",),
        )
        self.assertEqual(handover.preserved_slot_ids, ("L-01",))
        self.assertEqual(handover.sealed_specimen_serials, (ORIG,))
        self.assertEqual(cabinet.slots["L-01"].occupant_serial, ORIG)
        self.assertTrue(cabinet.verify_event_chain())
        with self.assertRaises(Exception):
            cabinet.handover_shift(
                "CAB-HO-1",
                at="2026-12-06T08:09:00Z",
                from_shift="early",
                to_shift="second",
                preserved_slot_ids=("L-01",),
            )

    def test_late_correction_and_remediation_append_new_records(self):
        teller, _, issued = closed_teller()
        cert = certificate_for(teller)
        cabinet = cabinet_with_two_same_type()

        correction = cabinet.apply_correction(
            "CORR-1",
            at="2026-12-06T09:05:00Z",
            source="late count",
            serial=OTHER,
            reason="fix transposed paper tag",
            changes={"label_workorder": ("WO-X", "WO-OTHER-14")},
        )
        with self.assertRaises(Exception):
            cabinet.apply_correction(
                "CORR-BAD",
                at="2026-12-06T09:06:00Z",
                source="late count",
                serial=OTHER,
                reason="stale expected value",
                changes={"label_workorder": ("WO-X", "WO-OTHER-14")},
            )

        remediation = cabinet.remediate_misassignment(
            case_id="REM-1",
            at="2026-12-06T09:10:00Z",
            correction=correction,
            wrong_serial=OTHER,
            old_allocation_ref="PAPER-OLD-WO-X",
            rightful_workorder="WO-OTHER-14",
            rightful_payer="dana",
            target_slot_id="TRAY-OTHER",
        )
        self.assertEqual(cabinet.items[OTHER].label_workorder, "WO-OTHER-14")
        self.assertEqual(cabinet.items[OTHER].state, "ready_at_pickup")
        self.assertEqual(cabinet.slots["TRAY-OTHER"].occupant_serial, OTHER)
        self.assertEqual(remediation.event_id, cabinet.remediations["REM-1"].event_id)
        self.assertTrue(cabinet.verify_event_chain())

        # Old ledger objects are not mutated by cabinet remediation.
        ok, errors = verify_clearance(cert, teller.trusted())
        self.assertTrue(ok, errors)
        self.assertIs(teller.closed_result("WO-X"), issued)
        self.assertEqual(teller.closed_result("WO-X").payment, issued.payment)

    def test_promised_conveyor_delivery_executes_once(self):
        cabinet = cabinet_with_two_same_type()
        promise = cabinet.promise_delivery(
            "DEL-1",
            at="2026-12-06T09:55:00Z",
            workorder="WO-X",
            serial=ORIG,
            recipient="bob",
            promised_at="2026-12-06T10:00:00Z",
        )
        first = cabinet.execute_delivery_promise(promise.action_id, at="2026-12-06T10:00:00Z")
        second = cabinet.execute_delivery_promise(promise.action_id, at="2026-12-06T10:01:00Z")
        self.assertFalse(first.already_executed)
        self.assertTrue(second.already_executed)
        self.assertEqual(cabinet.items[ORIG].state, "ready_at_pickup")
        self.assertIsNone(cabinet.slots["L-01"].occupant_serial)
        self.assertEqual(
            len([e for e in cabinet.log.events if e.kind == EVENT_DELIVERY_EXECUTED]), 1
        )

    def test_end_to_end_drill_script_passes_and_writes_artifact(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            report = drill.run_drill(Path(tmp))
            artifact = Path(tmp) / "c0_pickup_review_transcript.json"
            self.assertTrue(artifact.exists())
            payload = json.loads(artifact.read_text(encoding="utf-8"))
            self.assertEqual(report["passed"], report["total"])
            self.assertEqual(payload["passed"], payload["total"])
            self.assertGreaterEqual(report["total"], 20)


if __name__ == "__main__":
    unittest.main(verbosity=2)
