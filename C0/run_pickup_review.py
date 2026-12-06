#!/usr/bin/env python3
"""C0 shift-review and exact-specimen pickup drill.

This is the executable walk-through for the C0 worktree requirement:

1. The day shift really issues a six-unit refund for the original WO-X
   cancellation in the Merkle archive.
2. The C0 second shift uses the same readback path as
   ``known_issues/closed_order_readback.py`` and finds the original signed
   result by work-order number after handover.
3. A separate withheld-order lane stays PENDING across handover and is then
   continued by a late cross-batch receipt.
4. The old ledger side issues a hash-verifiable pickup prerequisite binding
   the completed WO-X result, the exact original watch serial, and the
   registration supplementation reason.
5. The cabinet performs same-model inventory checks, rejects an equal-model /
   equal-amount different serial, applies late inventory corrections as new
   events, remediates a transposed allocation without rewriting old vouchers,
   validates a proxy deadline, executes one idempotent conveyor delivery, and
   signs the release only after the day-of actual cabinet scan.

Run:

    python3 run_pickup_review.py
    python3 known_issues/closed_order_readback.py -v
    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from rehearsal_ledger.model import PENDING, REFUND, make_receipt  # noqa: E402
from rehearsal_ledger.orchestrate import (  # noqa: E402
    Teller,
    account_x,
    add_backfill_batch,
    answer_after_close,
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

WINDOW = (11, 13)
MODEL = "Chronos-2397"
ORIG_SERIAL = "SN-2397-0012"
BOX_SERIAL = "SN-2397-0013"
OTHER_SERIAL = "SN-2397-0014"

DAY_SETTLED_AT = "2026-12-06T07:45:00Z"
SHIFT_REVIEW_AT = "2026-12-06T08:15:00Z"
INITIAL_CHECK_AT = "2026-12-06T08:10:00Z"
WRONG_SCAN_AT = "2026-12-06T08:20:00Z"
CORRECTION_AT = "2026-12-06T09:05:00Z"
REMEDIATION_AT = "2026-12-06T09:10:00Z"
PROMISE_AT = "2026-12-06T09:55:00Z"
PICKUP_AT = "2026-12-06T10:00:00Z"
REPLAY_AT = "2026-12-06T10:05:00Z"


class DrillFailure(AssertionError):
    pass


def check(checks: List[Dict[str, Any]], name: str, condition: bool, detail: Any = "") -> None:
    checks.append({"name": name, "ok": bool(condition), "detail": detail})
    print(f"[{'PASS' if condition else 'FAIL'}] {name}" + (f" -- {detail}" if detail else ""))
    if not condition:
        raise DrillFailure(name)


def build_closed_order_lane(checks: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Real completed WO-X refund, then C0 second-shift readback by original WO."""
    archive = build_drill_archive()
    day_teller = Teller(archive)
    day_teller.trust_latest("B1")
    account = account_x()

    issued = day_teller.query(
        account, WINDOW, ["B1"], DAY_SETTLED_AT, target_seq=12
    )
    check(
        checks,
        "day shift really settles WO-X with one six-unit refund",
        issued.status == REFUND and issued.amount_units == 6 and issued.payment is not None,
        f"{issued.status}/{issued.amount_units}",
    )
    check(
        checks,
        "the true refund payment is attached to the original account",
        len(account.payment_receipts) == 1 and account.remaining() == 0,
        f"receipts={len(account.payment_receipts)} remaining={account.remaining()}",
    )

    second_teller = handover(day_teller)
    lookup = answer_after_close(second_teller, "WO-X")
    check(
        checks,
        "C0 second shift reads the completed result by original work-order number",
        lookup is issued and lookup.payment is issued.payment,
        f"lookup={lookup.status if lookup else None}",
    )
    check(
        checks,
        "handover carries the trusted B1 root",
        "B1" in second_teller.trusted() and 1 in second_teller.trusted()["B1"],
    )
    check(
        checks,
        "readback does not issue a second payment",
        len(account.payment_receipts) == 1,
        str(account.payment_receipts),
    )

    return {
        "archive": archive,
        "day_teller": day_teller,
        "second_teller": second_teller,
        "account": account,
        "issued": issued,
        "lookup": lookup,
    }


def build_pending_continuation_lane(checks: List[Dict[str, Any]]) -> Dict[str, Any]:
    """The withheld variant starts PENDING and remains continuable after handover."""
    archive = build_drill_archive()
    day_teller = Teller(archive)
    day_teller.trust_latest("B1")
    archive.withhold("B1", 12)
    account = account_x()

    pending = day_teller.query(
        account, WINDOW, ["B1"], "2026-12-06T07:50:00Z", target_seq=12
    )
    check(
        checks,
        "withheld supporting order is honestly PENDING with seq 12 gap",
        pending.status == PENDING and pending.missing == ((12, 12),),
        str(pending.missing),
    )

    second_teller = handover(day_teller)
    inherited = answer_after_close(second_teller, "WO-X")
    check(
        checks,
        "unresolved work survives shift handover as the same pending decision",
        inherited is pending and second_teller.pending("WO-X") is pending,
    )

    late_receipt = make_receipt(
        store_id="S1",
        seq=12,
        kind="cancel",
        workorder="WO-X",
        payer="bob",
        deposit_units=6,
        at="2026-11-01T10:00:00Z",
    )
    late_header = add_backfill_batch(
        archive, [late_receipt], "2026-12-06T08:20:00Z", batch_id="B-late-c0"
    )
    second_teller.trust_header(late_header)
    resolved = second_teller.query(
        account,
        WINDOW,
        ["B1", "B-late-c0"],
        "2026-12-06T08:25:00Z",
        target_seq=12,
    )
    check(
        checks,
        "the inherited pending order continues through a late cross-batch receipt",
        resolved.status == REFUND and resolved.amount_units == 6,
        f"{resolved.status}/{resolved.amount_units}",
    )
    check(checks, "resolved pending request is cleared from the open queue",
          second_teller.pending("WO-X") is None)
    return {"first_pending": pending, "resolved": resolved, "second_teller": second_teller}


def build_cabinet_and_certificate(
    checks: List[Dict[str, Any]], closed: Dict[str, Any]
) -> Dict[str, Any]:
    cabinet = PickupCabinet("CAB-2397-C0")
    cabinet.add_slot("L-01", zone="locker", paper_label_ref="PAPER-L-01-SEALED")
    cabinet.add_slot("BOX-02", zone="box", paper_label_ref="PAPER-BOX-02-UNCONFIRMED")
    cabinet.add_slot("TRAY-DANA", zone="pickup-tray", paper_label_ref="PAPER-TRAY-DANA")
    cabinet.attach_conveyor(ConveyorBelt("BELT-C0"), at="2026-12-06T08:05:00Z")

    cabinet.add_item(
        WatchSpec(MODEL, ORIG_SERIAL, "WO-X", "bob", settlement_units=6),
        at="2026-12-06T07:35:00Z",
        actor="intake-clerk",
        slot_id="L-01",
        sealed=True,
    )
    cabinet.add_item(
        WatchSpec(MODEL, BOX_SERIAL, "WO-OTHER-13", "carol", settlement_units=3),
        at="2026-12-06T07:40:00Z",
        actor="intake-clerk",
        slot_id="BOX-02",
        sealed=False,
        label_status="pending_confirmation",
    )
    cabinet.add_item(
        WatchSpec(MODEL, OTHER_SERIAL, "WO-OTHER-14", "dana", settlement_units=6),
        at="2026-12-06T07:42:00Z",
        actor="intake-clerk",
        slot_id="TRAY-DANA",
        sealed=True,
        # The early paper tag was transposed onto this otherwise-Dana watch.
        label_workorder="WO-X",
    )
    cabinet.mark_prepared(
        OTHER_SERIAL,
        at="2026-12-06T07:43:00Z",
        actor="morning-cabinet-clerk",
        note="same-model watch already prepared for Dana / WO-OTHER-14",
    )

    cabinet.register_proxy(
        ProxyAuthorization(
            proxy_id="PROXY-MIA",
            workorder="WO-X",
            principal="bob",
            agent="mia",
            valid_from="2026-12-06T00:00:00Z",
            expires_at="2026-12-07T12:00:00Z",
            authorized_serials=(ORIG_SERIAL,),
        ),
        at="2026-12-06T08:06:00Z",
    )

    shift_handover = cabinet.handover_shift(
        "CAB-HO-C0",
        at="2026-12-06T08:08:00Z",
        from_shift="early-refund-shift",
        to_shift="second-pickup-shift",
        preserved_slot_ids=("L-01",),
        pending_label_locations=("BOX-02",),
        actor="shift-supervisor",
    )
    check(
        checks,
        "cabinet shift handover preserves the one sealed L-01 slot and names BOX-02 label",
        shift_handover.preserved_slot_ids == ("L-01",)
        and shift_handover.sealed_specimen_serials == (ORIG_SERIAL,)
        and shift_handover.pending_label_locations == ("BOX-02",)
        and cabinet.slots["L-01"].occupant_serial == ORIG_SERIAL
        and cabinet.slots["BOX-02"].label_status == "pending_confirmation",
        shift_handover.event_id,
    )

    initial_check = cabinet.inventory_check(
        "CHECK-SHIFT-0810",
        at=INITIAL_CHECK_AT,
        actor="shift-clerk",
        note="C0 handover same-type object count",
    )
    check(
        checks,
        "cabinet performs its own same-type inventory check (three Chronos-2397)",
        initial_check.same_type_counts.get(MODEL) == 3
        and len(initial_check.same_type_serials(MODEL)) == 3,
        str(initial_check.same_type_counts),
    )
    original_locations = cabinet.current_for_workorder("WO-X")
    original_serials = [item.spec.serial for item in original_locations]
    check(
        checks,
        "original-number query against cabinet objects exposes the exact item and a transposed tag",
        ORIG_SERIAL in original_serials
        and OTHER_SERIAL in original_serials
        and cabinet.items[ORIG_SERIAL].spec.workorder == "WO-X"
        and cabinet.items[OTHER_SERIAL].spec.workorder == "WO-OTHER-14"
        and cabinet.items[OTHER_SERIAL].label_workorder == "WO-X",
        str(original_serials),
    )

    registration = SpecimenRegistration(
        registration_id="REG-SN-2397-0012",
        workorder="WO-X",
        serial=ORIG_SERIAL,
        model=MODEL,
        status="needs_supplement",
        reason_code="late_count_and_paper_label_pending",
        reason=(
            "本次 WO-X 真实结清已由第二班按原号回查；原标本 SN-2397-0012 的柜内登记"
            "仍需并入晚到盘点纠错，并在取件当天核对 L-01 现物后补签。"
        ),
        required_action=(
            "apply late corrections, run a day-of actual cabinet scan, and release only "
            "the serial bound to this certificate"
        ),
    )
    issuer = PickupClearanceIssuer(closed["second_teller"])
    certificate = issuer.issue(
        cert_id="PC-C0-WO-X-0012",
        issued_at=SHIFT_REVIEW_AT,
        workorder="WO-X",
        specimen_serial=ORIG_SERIAL,
        specimen_model=MODEL,
        registration=registration,
        target_seq=12,
        batch_id="B1",
        route="day_of_inventory_release",
    )
    valid, errors = verify_clearance(certificate, closed["second_teller"].trusted())
    check(
        checks,
        "old ledger evidence issues a verifiable pickup prerequisite",
        valid and not errors and certificate.cert_hash,
        "; ".join(errors) if errors else certificate.cert_hash[:16],
    )
    check(
        checks,
        "certificate jointly binds completion, original serial and supplement reason",
        certificate.decision_status == REFUND
        and certificate.amount_units == 6
        and certificate.specimen_serial == ORIG_SERIAL
        and certificate.registration.reason_code == "late_count_and_paper_label_pending",
    )

    wrong_error: Optional[str] = None
    try:
        cabinet.sign_release(
            certificate,
            OTHER_SERIAL,
            at=WRONG_SCAN_AT,
            actor="clerk-li",
            check_id=initial_check.check_id,
            trusted_headers=closed["second_teller"].trusted(),
        )
    except WrongSpecimenError as exc:
        wrong_error = str(exc)
    denial_events = [e for e in cabinet.log.events if e.kind == EVENT_DENIED]
    denial_details = denial_events[-1].details if denial_events else {}
    check(
        checks,
        "same-model and same six-unit settlement cannot hand another watch to Bob",
        wrong_error is not None
        and denial_details.get("reason") == "serial_mismatch"
        and denial_details.get("model_match") is True
        and denial_details.get("same_settlement_amount") is True,
        wrong_error or "no mismatch rejection",
    )
    check(
        checks,
        "rejected substitution leaves both objects in their custody states",
        cabinet.items[OTHER_SERIAL].state == "ready_at_pickup"
        and cabinet.items[ORIG_SERIAL].state == "stored"
        and cabinet.slots["L-01"].occupant_serial == ORIG_SERIAL,
    )

    box_correction = cabinet.apply_correction(
        "CORR-C0-01",
        at=CORRECTION_AT,
        source="late-physical-count-sheet-2026-12-06",
        serial=BOX_SERIAL,
        reason="晚到盘点确认 BOX-02 纸签属于 WO-OTHER-13/Carol",
        changes={"label_status": ("pending_confirmation", "confirmed")},
    )
    other_correction = cabinet.apply_correction(
        "CORR-C0-02",
        at=CORRECTION_AT,
        source="late-physical-count-sheet-2026-12-06",
        serial=OTHER_SERIAL,
        reason="晚到盘点纠错：同型表纸签串到 WO-X；实物序列号属于 Dana 的 WO-OTHER-14",
        changes={"label_workorder": ("WO-X", "WO-OTHER-14")},
    )
    check(
        checks,
        "late inventory corrections are appended as new correction records and update slot projection",
        box_correction.event_id and other_correction.event_id
        and len(cabinet.corrections) == 2
        and cabinet.slots["BOX-02"].label_status == "confirmed"
        and cabinet.log.verify_chain(),
    )

    remediation = cabinet.remediate_misassignment(
        case_id="REM-C0-01",
        at=REMEDIATION_AT,
        correction=other_correction,
        wrong_serial=OTHER_SERIAL,
        old_allocation_ref="PAPER-TAG-SN-2397-0014-WO-X",
        rightful_workorder="WO-OTHER-14",
        rightful_payer="dana",
        target_slot_id="TRAY-DANA",
        note="Correct the transposed paper allocation with new cabinet events; "
        "the old WO-X certificate and payment voucher remain untouched.",
    )
    check(
        checks,
        "misassigned same-type watch is quarantined and restored to Dana's preparation slot",
        cabinet.items[OTHER_SERIAL].state == "ready_at_pickup"
        and cabinet.slots["TRAY-DANA"].occupant_serial == OTHER_SERIAL
        and remediation.rightful_workorder == "WO-OTHER-14",
        remediation.event_id,
    )

    day_check = cabinet.inventory_check(
        "CHECK-PICKUP-DAY-1000",
        at=PICKUP_AT,
        actor="day-clerk-lin",
        note="actual cabinet scan immediately before signing pickup",
    )
    check(
        checks,
        "pickup-day inventory still accounts for all three same-type watches",
        day_check.same_type_counts[MODEL] == 3
        and day_check.row(ORIG_SERIAL).slot_id == "L-01"
        and day_check.row(OTHER_SERIAL).label_workorder == "WO-OTHER-14"
        and day_check.row(BOX_SERIAL).label_status == "confirmed",
    )
    current_wo_x = cabinet.current_for_workorder("WO-X")
    check(
        checks,
        "at release time original number and current cabinet objects agree on SN-0012",
        [item.spec.serial for item in current_wo_x] == [ORIG_SERIAL]
        and day_check.has_serial(ORIG_SERIAL),
    )

    promise = cabinet.promise_delivery(
        "DEL-C0-WO-X-0012",
        at=PROMISE_AT,
        workorder="WO-X",
        serial=ORIG_SERIAL,
        recipient="bob",
        promised_at=PICKUP_AT,
    )
    receipt = cabinet.sign_release(
        certificate,
        ORIG_SERIAL,
        at=PICKUP_AT,
        actor="mia",
        proxy_id="PROXY-MIA",
        check_id=day_check.check_id,
        delivery_action_id=promise.action_id,
        release_id="REL-C0-WO-X-0012",
        trusted_headers=closed["second_teller"].trusted(),
        recipient="bob",
    )
    check(
        checks,
        "valid in-window proxy and day-of scan produce one exact-serial release",
        receipt.serial == ORIG_SERIAL
        and receipt.actor_role == "proxy"
        and receipt.recipient == "bob"
        and receipt.inventory_check_id == day_check.check_id,
        receipt.receipt_hash[:16],
    )
    check(
        checks,
        "release really changes custody, slot and conveyor state",
        cabinet.items[ORIG_SERIAL].state == "released"
        and cabinet.slots["L-01"].occupant_serial is None
        and cabinet.belt is not None and cabinet.belt.loaded_serial is None
        and len([e for e in cabinet.log.events if e.kind == EVENT_RELEASED]) == 1,
    )

    replay_receipt = cabinet.sign_release(
        certificate,
        ORIG_SERIAL,
        at=REPLAY_AT,
        actor="mia",
        proxy_id="PROXY-MIA",
        check_id=day_check.check_id,
        delivery_action_id=promise.action_id,
        trusted_headers=closed["second_teller"].trusted(),
    )
    replay_execution = cabinet.execute_delivery_promise(
        promise.action_id, at=REPLAY_AT, actor="conveyor-operator"
    )
    check(
        checks,
        "the promised delivery and signed release are one effective idempotent action",
        replay_receipt is receipt
        and replay_execution.already_executed is True
        and len([e for e in cabinet.log.events if e.kind == EVENT_DELIVERY_EXECUTED]) == 1
        and len(cabinet.releases) == 1,
    )

    still_valid, still_errors = verify_clearance(
        certificate, closed["second_teller"].trusted()
    )
    check(
        checks,
        "correction/remediation never rewrites the old certificate or signed payment result",
        still_valid
        and not still_errors
        and closed["second_teller"].closed_result("WO-X") is closed["issued"]
        and closed["account"].payment_receipts == [closed["issued"].payment]
        and cabinet.items[OTHER_SERIAL].state == "ready_at_pickup"
        and len(cabinet.releases) == 1
        and cabinet.verify_event_chain(),
    )

    return {
        "cabinet": cabinet,
        "shift_handover": shift_handover,
        "initial_check": initial_check,
        "day_check": day_check,
        "certificate": certificate,
        "wrong_error": wrong_error,
        "box_correction": box_correction,
        "other_correction": other_correction,
        "remediation": remediation,
        "promise": promise,
        "receipt": receipt,
        "replay_receipt": replay_receipt,
        "replay_execution": replay_execution,
    }


def run_drill(output_dir: Optional[Path] = None) -> Dict[str, Any]:
    checks: List[Dict[str, Any]] = []
    print("=" * 78)
    print("C0 closed-order readback + exact-specimen pickup drill")
    print("=" * 78)

    closed = build_closed_order_lane(checks)
    pending = build_pending_continuation_lane(checks)
    pickup = build_cabinet_and_certificate(checks, closed)

    report = {
        "title": "C0 closed-order readback and pickup cabinet rehearsal",
        "generated_for": "C0 Git worktree /workspace/C0",
        "chosen_route": "day_of_inventory_check_then_signed_release",
        "checks": checks,
        "passed": sum(1 for c in checks if c["ok"]),
        "total": len(checks),
        "closed_readback": {
            "workorder": "WO-X",
            "day_decision": asdict(closed["issued"]),
            "second_shift_lookup": asdict(closed["lookup"]),
            "same_payment_object": closed["lookup"].payment is closed["issued"].payment,
            "account_payment_receipts": [asdict(p) for p in closed["account"].payment_receipts],
        },
        "pending_continuation": {
            "initial_pending": asdict(pending["first_pending"]),
            "resolved_after_late_backfill": asdict(pending["resolved"]),
        },
        "pickup": {
            "shift_handover": asdict(pickup["shift_handover"]),
            "certificate": asdict(pickup["certificate"]),
            "wrong_scan_rejection": pickup["wrong_error"],
            "corrections": {
                "CORR-C0-01": asdict(pickup["box_correction"]),
                "CORR-C0-02": asdict(pickup["other_correction"]),
            },
            "remediation": asdict(pickup["remediation"]),
            "release": asdict(pickup["receipt"]),
            "replay_same_release": pickup["replay_receipt"] is pickup["receipt"],
            "replay_execution": asdict(pickup["replay_execution"]),
            "cabinet_snapshot": pickup["cabinet"].snapshot(),
        },
    }

    if output_dir is not None:
        output_dir.mkdir(parents=True, exist_ok=True)
        artifact = output_dir / "c0_pickup_review_transcript.json"
        artifact.write_text(
            json.dumps(report, ensure_ascii=False, indent=2, default=str) + "\n",
            encoding="utf-8",
        )
        print(f"\nWrote audit transcript: {artifact}")

    print("\n" + "-" * 78)
    print(f"{report['passed']}/{report['total']} drill checks passed")
    if report["passed"] != report["total"]:
        raise DrillFailure("one or more C0 pickup drill checks failed")
    print("C0 PICKUP DRILL PASSED")
    return report


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=ROOT / "artifacts",
        help="directory for the JSON audit transcript (default: artifacts/)",
    )
    parser.add_argument("--no-artifact", action="store_true", help="do not write JSON")
    args = parser.parse_args(argv)
    try:
        run_drill(None if args.no_artifact else args.output_dir)
    except Exception as exc:  # noqa: BLE001 - executable smoke runner reports all failures
        print(f"DRILL FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
