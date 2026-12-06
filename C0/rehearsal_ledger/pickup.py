"""Physical pickup cabinet for settled repair orders.

The rehearsal ledger proves that an old work order reached a terminal,
verifiable result.  This module answers the separate cabinet question:

* which exact physical specimen is allowed to leave the cabinet;
* whether its custody state really changed (stored -> conveyor -> ready ->
  released, or blocked/quarantined/returned);
* whether a same-model watch with the same settlement amount is a different
  object and must never be substituted for the original serial;
* whether a proxy is within its authorised pickup window; and
* how late inventory corrections and misassignment remediation are recorded
  as *new* events instead of rewriting old receipts, decisions or vouchers.

The cabinet is event-sourced in memory.  Every state transition appends a
hash-chained :class:`CabinetEvent`; the mutable item/slot state is only a
projection of those events plus the explicit correction records.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from .archive import verify_proof
from .canonical import canonical_bytes, sha256_hex
from .model import (
    PAID,
    REFUND,
    BatchHeader,
    Decision,
    InclusionProof,
    PaymentReceipt,
)

# Physical custody states.
STORED = "stored"
ON_CONVEYOR = "on_conveyor"
READY_AT_PICKUP = "ready_at_pickup"
RELEASED = "released"
QUARANTINED = "quarantined"

# Event kinds.
EVENT_RECEIVED = "specimen_received"
EVENT_SEALED = "custody_sealed"
EVENT_PREPARED = "specimen_prepared"
EVENT_SLOT_CLEARED = "slot_cleared"
EVENT_INVENTORY_CHECKED = "inventory_checked"
EVENT_CORRECTION = "inventory_corrected"
EVENT_PROXY_REGISTERED = "proxy_registered"
EVENT_SHIFT_HANDOVER = "shift_handover"
EVENT_PROMISE = "delivery_promised"
EVENT_CONVEYOR_CONNECTED = "conveyor_connected"
EVENT_CONVEYOR_LOADED = "conveyor_loaded"
EVENT_DELIVERY_EXECUTED = "delivery_action_executed"
EVENT_DENIED = "pickup_denied"
EVENT_RELEASED = "pickup_released"
EVENT_QUARANTINED = "custody_quarantined"
EVENT_RESTORED = "custody_restored"
EVENT_REMEDIATED = "misassignment_remediated"

REGISTRATION_NEEDS_SUPPLEMENT = "needs_supplement"
REGISTRATION_CONFIRMED = "confirmed"

ZERO_HASH = "0" * 64


class PickupError(Exception):
    """Base class for pickup-cabinet failures."""


class ClearanceError(PickupError):
    """A ledger-side pickup precondition is missing or invalid."""


class WrongSpecimenError(PickupError):
    """The scanned object is not the exact specimen bound to the clearance."""


class CabinetStateError(PickupError):
    """A custody transition is invalid for the item's current state."""


class ProxyAuthorizationError(PickupError):
    """A proxy is missing, expired, or not authorised for this pickup."""


class InventoryError(PickupError):
    """An inventory check/correction does not match the cabinet."""


class DeliveryError(PickupError):
    """A conveyor/delivery action cannot be executed."""


def parse_timestamp(value: str) -> datetime:
    """Parse an ISO-8601 timestamp, treating a bare value as UTC."""
    text = value
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def content_hash(value: Any) -> str:
    """Stable hash for a JSON-compatible payload or dataclass projection."""
    return sha256_hex(canonical_bytes(value))


def seal_dataclass(obj: Any, hash_field: Optional[str] = None) -> Any:
    """Return a frozen dataclass copy with its self-describing hash filled."""
    if hash_field is None:
        for candidate in ("cert_hash", "receipt_hash", "record_hash"):
            if hasattr(obj, candidate):
                hash_field = candidate
                break
    if hash_field is None:
        raise PickupError("cannot seal a dataclass without a hash field")
    payload = asdict(obj)
    payload.pop(hash_field, None)
    digest = content_hash(payload)
    return replace(obj, **{hash_field: digest})


# ---------------------------------------------------------------------------
# Ledger-side pickup precondition certificate
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SpecimenRegistration:
    """The physical specimen registration cross-reference.

    The Merkle archive proves the work-order result.  It does not itself know
    the watch serial; this record is the old ledger evidence end's explicit
    binding to the original specimen and to the still-missing registration
    supplementation reason.
    """

    registration_id: str
    workorder: str
    serial: str
    model: str
    status: str = REGISTRATION_NEEDS_SUPPLEMENT
    reason_code: str = "paper_label_registration_pending"
    reason: str = "physical specimen registration still needs the paper-label/count correction to be entered"
    required_action: str = "post the late inventory correction and confirm the original serial at pickup"


@dataclass(frozen=True)
class PickupClearanceCertificate:
    """A verifiable prerequisite for cabinet pickup, not a release itself."""

    cert_id: str
    issued_at: str
    store_id: str
    workorder: str
    payer: str
    specimen_serial: str
    specimen_model: str
    route: str
    registration: SpecimenRegistration
    decision_status: str
    decision_basis: str
    decision_reason: str
    amount_units: int
    payment: PaymentReceipt
    payment_hash: str
    batch_id: str
    version: int
    seq: int
    root: str
    tree_size: int
    proof: InclusionProof
    header: BatchHeader
    cert_hash: str = ""

    def canonical_payload(self) -> Dict[str, Any]:
        payload = asdict(self)
        payload.pop("cert_hash", None)
        return payload


def verify_clearance(
    certificate: PickupClearanceCertificate,
    trusted_headers: Optional[Dict[str, Dict[int, BatchHeader]]] = None,
) -> Tuple[bool, List[str]]:
    """Verify certificate hash, Merkle evidence, and every binding."""
    errors: List[str] = []

    expected_hash = content_hash(certificate.canonical_payload())
    if not _constant_equal(expected_hash, certificate.cert_hash):
        errors.append("certificate content hash does not match")

    header = certificate.header
    if trusted_headers is not None:
        trusted = trusted_headers.get(certificate.batch_id, {}).get(certificate.version)
        if trusted is None:
            errors.append(
                f"no trusted header for {certificate.batch_id} v{certificate.version}"
            )
        else:
            header = trusted
            if trusted.root != certificate.header.root:
                errors.append("embedded header root differs from trusted root")

    if not verify_proof(certificate.proof, header):
        errors.append("Merkle receipt proof does not verify against the commitment")

    receipt = certificate.proof.receipt
    if receipt.workorder != certificate.workorder:
        errors.append("proof receipt work-order does not match certificate")
    if receipt.store_id != certificate.store_id:
        errors.append("proof receipt store does not match certificate")
    if receipt.seq != certificate.seq or certificate.proof.seq != certificate.seq:
        errors.append("proof sequence does not match certificate")
    if certificate.payment.workorder != certificate.workorder:
        errors.append("payment receipt work-order does not match certificate")
    if certificate.payer != certificate.payment.payer:
        errors.append("certificate payer does not match payment recipient")

    payment_hash = content_hash(asdict(certificate.payment))
    if not _constant_equal(payment_hash, certificate.payment_hash):
        errors.append("payment receipt hash does not match certificate")

    if certificate.decision_status not in (REFUND, PAID):
        errors.append(
            f"pickup clearance requires a completed refund/paid result, got {certificate.decision_status}"
        )
    if not certificate.specimen_serial:
        errors.append("original specimen serial is missing")
    if certificate.registration.serial != certificate.specimen_serial:
        errors.append("registration serial does not bind the certificate specimen")
    if certificate.registration.workorder != certificate.workorder:
        errors.append("registration work-order does not match certificate")
    if not certificate.registration.reason.strip():
        errors.append("registration supplementation reason is required")

    return not errors, errors


def _constant_equal(left: str, right: str) -> bool:
    if len(left) != len(right):
        return False
    result = 0
    for a, b in zip(left, right):
        result |= ord(a) ^ ord(b)
    return result == 0


class PickupClearanceIssuer:
    """Issue pickup prerequisites from a shift-readable ledger teller."""

    def __init__(self, teller: Any):
        self.teller = teller
        self.issued: Dict[str, PickupClearanceCertificate] = {}

    def issue(
        self,
        *,
        cert_id: str,
        issued_at: str,
        workorder: str,
        specimen_serial: str,
        specimen_model: str,
        registration: SpecimenRegistration,
        target_seq: int,
        batch_id: str = "B1",
        route: str = "day_of_inventory_release",
    ) -> PickupClearanceCertificate:
        decision = self.teller.closed_result(workorder)
        if decision is None:
            decision = self.teller.readback(workorder)
        if decision is None:
            raise ClearanceError(f"no shift-readable result for {workorder!r}")
        if decision.status not in (REFUND, PAID):
            raise ClearanceError(
                f"cannot issue pickup prerequisite from {workorder!r}: {decision.status}"
            )
        if decision.payment is None:
            raise ClearanceError(f"completed decision for {workorder!r} has no payment receipt")

        archive = self.teller.archive
        proof = archive.prove(batch_id, target_seq)
        header = archive.header(batch_id, proof.version)
        trusted = self.teller.trusted().get(batch_id, {}).get(proof.version)
        if trusted is None:
            raise ClearanceError(f"batch {batch_id!r} v{proof.version} is not trusted")
        if trusted.root != header.root or trusted.version != header.version:
            raise ClearanceError("archive header differs from the trusted shift root")
        if not verify_proof(proof, trusted):
            raise ClearanceError("completed order receipt failed Merkle verification")
        if proof.receipt.workorder != workorder:
            raise ClearanceError(
                f"seq {target_seq} proves {proof.receipt.workorder!r}, not {workorder!r}"
            )

        payment_hash = content_hash(asdict(decision.payment))
        certificate = PickupClearanceCertificate(
            cert_id=cert_id,
            issued_at=issued_at,
            store_id=proof.receipt.store_id,
            workorder=workorder,
            payer=decision.payment.payer,
            specimen_serial=specimen_serial,
            specimen_model=specimen_model,
            route=route,
            registration=registration,
            decision_status=decision.status,
            decision_basis=decision.basis or "",
            decision_reason=decision.reason,
            amount_units=decision.amount_units,
            payment=decision.payment,
            payment_hash=payment_hash,
            batch_id=batch_id,
            version=proof.version,
            seq=target_seq,
            root=header.root,
            tree_size=header.tree_size,
            proof=proof,
            header=header,
        )
        certificate = seal_dataclass(certificate, "cert_hash")
        self.issued[certificate.cert_id] = certificate
        return certificate


# ---------------------------------------------------------------------------
# Cabinet physical objects, event log, conveyor and authorisations
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class WatchSpec:
    """A physical watch identity.  ``model`` is the same-type inspection key."""

    model: str
    serial: str
    workorder: str
    payer: str
    settlement_units: int = 0

    @property
    def type_key(self) -> str:
        return self.model


@dataclass
class LockerSlot:
    slot_id: str
    zone: str = "locker"
    occupant_serial: Optional[str] = None
    sealed: bool = False
    label_status: str = "confirmed"
    paper_label_ref: Optional[str] = None


@dataclass
class CustodyItem:
    spec: WatchSpec
    state: str = STORED
    slot_id: Optional[str] = None
    last_slot_id: Optional[str] = None
    sealed: bool = True
    location: str = "cabinet"
    label_workorder: Optional[str] = None
    label_status: str = REGISTRATION_CONFIRMED
    allocated_workorder: Optional[str] = None
    version: int = 1


@dataclass(frozen=True)
class CabinetEvent:
    sequence: int
    event_id: str
    at: str
    kind: str
    actor: str
    workorder: Optional[str]
    serial: Optional[str]
    slot_id: Optional[str]
    details: Dict[str, Any]
    prev_hash: str
    event_hash: str

    def hash_payload(self) -> Dict[str, Any]:
        return {
            "sequence": self.sequence,
            "event_id": self.event_id,
            "at": self.at,
            "kind": self.kind,
            "actor": self.actor,
            "workorder": self.workorder,
            "serial": self.serial,
            "slot_id": self.slot_id,
            "details": self.details,
            "prev_hash": self.prev_hash,
        }


class EventLog:
    """Append-only hash chain for cabinet custody actions."""

    def __init__(self) -> None:
        self.events: List[CabinetEvent] = []

    def record(
        self,
        kind: str,
        *,
        at: str,
        actor: str,
        workorder: Optional[str] = None,
        serial: Optional[str] = None,
        slot_id: Optional[str] = None,
        details: Optional[Dict[str, Any]] = None,
        event_id: Optional[str] = None,
    ) -> CabinetEvent:
        sequence = len(self.events) + 1
        prev_hash = self.events[-1].event_hash if self.events else ZERO_HASH
        resolved_id = event_id or f"EVT-{sequence:04d}"
        event = CabinetEvent(
            sequence=sequence,
            event_id=resolved_id,
            at=at,
            kind=kind,
            actor=actor,
            workorder=workorder,
            serial=serial,
            slot_id=slot_id,
            details=dict(details or {}),
            prev_hash=prev_hash,
            event_hash="",
        )
        event = replace(event, event_hash=content_hash(event.hash_payload()))
        self.events.append(event)
        return event

    def verify_chain(self) -> bool:
        previous = ZERO_HASH
        for event in self.events:
            if event.prev_hash != previous:
                return False
            if content_hash(event.hash_payload()) != event.event_hash:
                return False
            previous = event.event_hash
        return True


@dataclass(frozen=True)
class InventoryScanRow:
    serial: str
    model: str
    workorder: str
    payer: str
    state: str
    slot_id: Optional[str]
    label_workorder: Optional[str]
    label_status: str
    allocated_workorder: Optional[str]


@dataclass(frozen=True)
class InventoryCheck:
    check_id: str
    at: str
    cabinet_id: str
    rows: Tuple[InventoryScanRow, ...]
    same_type_counts: Dict[str, int]
    serials: Tuple[str, ...]
    note: str = ""

    def row(self, serial: str) -> Optional[InventoryScanRow]:
        return next((row for row in self.rows if row.serial == serial), None)

    def has_serial(self, serial: str) -> bool:
        return self.row(serial) is not None

    def same_type_serials(self, model: str) -> Tuple[str, ...]:
        return tuple(row.serial for row in self.rows if row.model == model)


@dataclass(frozen=True)
class CorrectionChange:
    field: str
    before: Any
    after: Any


@dataclass(frozen=True)
class InventoryCorrection:
    correction_id: str
    at: str
    source: str
    serial: str
    reason: str
    changes: Tuple[CorrectionChange, ...]
    event_id: str


@dataclass(frozen=True)
class ProxyAuthorization:
    proxy_id: str
    workorder: str
    principal: str
    agent: str
    valid_from: str
    expires_at: str
    authorized_serials: Tuple[str, ...] = ()

    def validate(self, at: str, workorder: str, serial: str, actor: str) -> None:
        now = parse_timestamp(at)
        if not (parse_timestamp(self.valid_from) <= now < parse_timestamp(self.expires_at)):
            raise ProxyAuthorizationError(
                f"proxy {self.proxy_id!r} is outside its pickup window at {at}"
            )
        if self.workorder != workorder:
            raise ProxyAuthorizationError(
                f"proxy {self.proxy_id!r} authorizes {self.workorder!r}, not {workorder!r}"
            )
        if self.authorized_serials and serial not in self.authorized_serials:
            raise ProxyAuthorizationError(
                f"proxy {self.proxy_id!r} is not authorised for specimen {serial!r}"
            )
        if actor != self.agent:
            raise ProxyAuthorizationError(
                f"actor {actor!r} is not the authorised agent {self.agent!r} for {self.proxy_id!r}"
            )


@dataclass(frozen=True)
class CabinetShiftHandover:
    handover_id: str
    at: str
    from_shift: str
    to_shift: str
    preserved_slot_ids: Tuple[str, ...]
    sealed_specimen_serials: Tuple[str, ...]
    pending_label_locations: Tuple[str, ...]
    event_id: str


@dataclass
class ConveyorBelt:
    belt_id: str
    position: str = "connected"
    stage: str = "idle"
    loaded_serial: Optional[str] = None

    def load(self, serial: str) -> None:
        if self.loaded_serial is not None:
            raise DeliveryError(f"conveyor {self.belt_id} already carries {self.loaded_serial}")
        self.loaded_serial = serial
        self.position = "running"
        self.stage = "intake"

    def move_to_pickup(self) -> None:
        if self.loaded_serial is None:
            raise DeliveryError("conveyor has no loaded specimen")
        self.stage = "pickup"
        self.position = "at_pickup"

    def unload(self, serial: str) -> None:
        if self.loaded_serial != serial:
            raise DeliveryError(
                f"conveyor carries {self.loaded_serial!r}, cannot unload {serial!r}"
            )
        self.loaded_serial = None
        self.position = "connected"
        self.stage = "idle"


@dataclass
class DeliveryPromise:
    action_id: str
    workorder: str
    serial: str
    recipient: str
    promised_at: str
    belt_id: str
    status: str = "promised"
    executed_at: Optional[str] = None
    event_id: Optional[str] = None


@dataclass(frozen=True)
class DeliveryExecution:
    action_id: str
    workorder: str
    serial: str
    executed_at: str
    event_id: str
    already_executed: bool = False


@dataclass(frozen=True)
class ReleaseReceipt:
    release_id: str
    cert_id: str
    workorder: str
    payer: str
    serial: str
    model: str
    slot_id: Optional[str]
    actor: str
    actor_role: str
    recipient: str
    released_at: str
    inventory_check_id: str
    delivery_action_id: Optional[str]
    event_id: str
    receipt_hash: str = ""


@dataclass(frozen=True)
class RemediationRecord:
    case_id: str
    at: str
    correction_id: str
    wrong_serial: str
    old_allocation_ref: str
    rightful_workorder: str
    rightful_payer: str
    actions: Tuple[str, ...]
    event_id: str
    note: str


class PickupCabinet:
    """A physical cabinet with exact-serial custody, checks and a conveyor."""

    def __init__(self, cabinet_id: str = "CAB-2397") -> None:
        self.cabinet_id = cabinet_id
        self.log = EventLog()
        self.specs: Dict[str, WatchSpec] = {}
        self.items: Dict[str, CustodyItem] = {}
        self.slots: Dict[str, LockerSlot] = {}
        self.checks: Dict[str, InventoryCheck] = {}
        self.corrections: Dict[str, InventoryCorrection] = {}
        self.proxies: Dict[str, ProxyAuthorization] = {}
        self.shift_handovers: Dict[str, CabinetShiftHandover] = {}
        self.promises: Dict[str, DeliveryPromise] = {}
        self.executions: Dict[str, DeliveryExecution] = {}
        self.releases: Dict[str, ReleaseReceipt] = {}
        self.releases_by_cert: Dict[str, ReleaseReceipt] = {}
        self.remediations: Dict[str, RemediationRecord] = {}
        self.belt: Optional[ConveyorBelt] = None

    # -- setup and physical state ---------------------------------------

    def add_slot(
        self,
        slot_id: str,
        *,
        zone: str = "locker",
        paper_label_ref: Optional[str] = None,
    ) -> LockerSlot:
        if slot_id in self.slots:
            raise PickupError(f"slot {slot_id!r} already exists")
        slot = LockerSlot(slot_id=slot_id, zone=zone, paper_label_ref=paper_label_ref)
        self.slots[slot_id] = slot
        return slot

    def attach_conveyor(self, belt: ConveyorBelt, *, at: str, actor: str = "cabinet-operator") -> None:
        self.belt = belt
        self.log.record(
            EVENT_CONVEYOR_CONNECTED,
            at=at,
            actor=actor,
            details={"belt_id": belt.belt_id, "position": belt.position},
        )

    def add_item(
        self,
        spec: WatchSpec,
        *,
        at: str,
        actor: str = "intake-clerk",
        slot_id: Optional[str] = None,
        sealed: bool = True,
        label_status: str = REGISTRATION_CONFIRMED,
        label_workorder: Optional[str] = None,
        allocated_workorder: Optional[str] = None,
    ) -> CustodyItem:
        if spec.serial in self.items:
            raise PickupError(f"specimen serial {spec.serial!r} already in cabinet")
        slot: Optional[LockerSlot] = None
        if slot_id is not None:
            slot = self.slots.get(slot_id)
            if slot is None:
                raise PickupError(f"unknown slot {slot_id!r}")
            if slot.occupant_serial is not None:
                raise CabinetStateError(f"slot {slot_id!r} occupied by {slot.occupant_serial}")
            slot.occupant_serial = spec.serial
            slot.sealed = sealed
            slot.label_status = label_status

        item = CustodyItem(
            spec=spec,
            state=STORED,
            slot_id=slot_id,
            sealed=sealed,
            location=slot_id or "cabinet",
            label_workorder=label_workorder or spec.workorder,
            label_status=label_status,
            allocated_workorder=allocated_workorder or spec.workorder,
        )
        self.specs[spec.serial] = spec
        self.items[spec.serial] = item
        self.log.record(
            EVENT_RECEIVED,
            at=at,
            actor=actor,
            workorder=spec.workorder,
            serial=spec.serial,
            slot_id=slot_id,
            details={
                "model": spec.model,
                "payer": spec.payer,
                "sealed": sealed,
                "label_status": label_status,
                "same_type_key": spec.type_key,
            },
        )
        if sealed:
            self.log.record(
                EVENT_SEALED,
                at=at,
                actor=actor,
                workorder=spec.workorder,
                serial=spec.serial,
                slot_id=slot_id,
                details={"sealed": True},
            )
        return item

    def mark_prepared(
        self, serial: str, *, at: str, actor: str = "cabinet-clerk", note: str = ""
    ) -> CustodyItem:
        """Move a stored specimen into the ready tray for a named recipient."""
        item = self.items.get(serial)
        if item is None:
            raise PickupError(f"cannot prepare unknown serial {serial!r}")
        if item.state != STORED:
            raise CabinetStateError(
                f"only stored specimens can be prepared; {serial} is {item.state}"
            )
        item.state = READY_AT_PICKUP
        item.location = item.slot_id or "pickup-tray"
        item.version += 1
        self.log.record(
            EVENT_PREPARED,
            at=at,
            actor=actor,
            workorder=item.allocated_workorder or item.spec.workorder,
            serial=serial,
            slot_id=item.slot_id,
            details={"note": note, "recipient": item.spec.payer},
        )
        return item

    def register_proxy(self, proxy: ProxyAuthorization, *, at: str, actor: str = "shift-supervisor") -> None:
        if proxy.proxy_id in self.proxies:
            raise PickupError(f"proxy {proxy.proxy_id!r} already registered")
        self.proxies[proxy.proxy_id] = proxy
        self.log.record(
            EVENT_PROXY_REGISTERED,
            at=at,
            actor=actor,
            workorder=proxy.workorder,
            details={
                "proxy_id": proxy.proxy_id,
                "principal": proxy.principal,
                "agent": proxy.agent,
                "valid_from": proxy.valid_from,
                "expires_at": proxy.expires_at,
                "authorized_serials": list(proxy.authorized_serials),
            },
        )

    def handover_shift(
        self,
        handover_id: str,
        *,
        at: str,
        from_shift: str,
        to_shift: str,
        preserved_slot_ids: Tuple[str, ...],
        pending_label_locations: Tuple[str, ...] = (),
        actor: str = "shift-supervisor",
    ) -> CabinetShiftHandover:
        """Record the physical cabinet state carried across a shift.

        The drill's second shift can reliably preserve one locked compartment
        (the sealed early refund specimen); boxes whose paper tags are still
        unconfirmed are named explicitly rather than silently treated as clean
        slots.
        """
        if handover_id in self.shift_handovers:
            raise PickupError(f"shift handover {handover_id!r} already recorded")

        sealed_serials: List[str] = []
        for slot_id in preserved_slot_ids:
            slot = self.slots.get(slot_id)
            if slot is None:
                raise PickupError(f"cannot preserve unknown slot {slot_id!r}")
            if slot.occupant_serial is not None:
                sealed_serials.append(slot.occupant_serial)

        pending_locations: List[str] = []
        for location_id in pending_label_locations:
            slot = self.slots.get(location_id)
            if slot is None:
                raise PickupError(f"unknown pending-label location {location_id!r}")
            if slot.label_status != REGISTRATION_CONFIRMED:
                pending_locations.append(location_id)

        event = self.log.record(
            EVENT_SHIFT_HANDOVER,
            at=at,
            actor=actor,
            details={
                "handover_id": handover_id,
                "from_shift": from_shift,
                "to_shift": to_shift,
                "preserved_slot_ids": list(preserved_slot_ids),
                "sealed_specimen_serials": sealed_serials,
                "pending_label_locations": pending_locations,
            },
        )
        record = CabinetShiftHandover(
            handover_id=handover_id,
            at=at,
            from_shift=from_shift,
            to_shift=to_shift,
            preserved_slot_ids=tuple(preserved_slot_ids),
            sealed_specimen_serials=tuple(sealed_serials),
            pending_label_locations=tuple(pending_locations),
            event_id=event.event_id,
        )
        self.shift_handovers[handover_id] = record
        return record

    def inventory_check(
        self,
        check_id: str,
        *,
        at: str,
        actor: str = "inventory-clerk",
        note: str = "",
    ) -> InventoryCheck:
        if check_id in self.checks:
            raise InventoryError(f"inventory check {check_id!r} already exists")
        rows: List[InventoryScanRow] = []
        counts: Dict[str, int] = {}
        for serial in sorted(self.items):
            item = self.items[serial]
            rows.append(
                InventoryScanRow(
                    serial=serial,
                    model=item.spec.model,
                    workorder=item.spec.workorder,
                    payer=item.spec.payer,
                    state=item.state,
                    slot_id=item.slot_id,
                    label_workorder=item.label_workorder,
                    label_status=item.label_status,
                    allocated_workorder=item.allocated_workorder,
                )
            )
            counts[item.spec.model] = counts.get(item.spec.model, 0) + 1
        check = InventoryCheck(
            check_id=check_id,
            at=at,
            cabinet_id=self.cabinet_id,
            rows=tuple(rows),
            same_type_counts=dict(sorted(counts.items())),
            serials=tuple(sorted(self.items)),
            note=note,
        )
        self.checks[check_id] = check
        self.log.record(
            EVENT_INVENTORY_CHECKED,
            at=at,
            actor=actor,
            details={
                "check_id": check_id,
                "same_type_counts": check.same_type_counts,
                "serials": list(check.serials),
                "note": note,
            },
        )
        return check

    def apply_correction(
        self,
        correction_id: str,
        *,
        at: str,
        source: str,
        serial: str,
        reason: str,
        changes: Dict[str, Tuple[Any, Any]],
        actor: str = "inventory-clerk",
    ) -> InventoryCorrection:
        if correction_id in self.corrections:
            raise InventoryError(f"correction {correction_id!r} already applied")
        item = self.items.get(serial)
        if item is None:
            raise InventoryError(f"cannot correct unknown serial {serial!r}")

        change_records: List[CorrectionChange] = []
        for field_name, (before, after) in changes.items():
            if field_name == "slot_id":
                current = item.slot_id
            elif field_name in {"label_workorder", "label_status", "allocated_workorder", "location", "sealed"}:
                current = getattr(item, field_name)
            else:
                raise InventoryError(f"correction field {field_name!r} is not projectable")
            if current != before:
                raise InventoryError(
                    f"correction {correction_id!r} expected {field_name}={before!r}, "
                    f"but cabinet has {current!r}"
                )
            change_records.append(CorrectionChange(field_name, before, after))

        event = self.log.record(
            EVENT_CORRECTION,
            at=at,
            actor=actor,
            serial=serial,
            details={
                "correction_id": correction_id,
                "source": source,
                "reason": reason,
                "changes": [asdict(change) for change in change_records],
            },
        )

        for change in change_records:
            if change.field == "slot_id":
                old_slot = self.slots.get(item.slot_id) if item.slot_id else None
                if old_slot is not None and old_slot.occupant_serial == serial:
                    old_slot.occupant_serial = None
                    old_slot.sealed = False
                new_slot = self.slots.get(change.after) if change.after else None
                if new_slot is not None:
                    if new_slot.occupant_serial is not None and new_slot.occupant_serial != serial:
                        raise CabinetStateError(
                            f"correction target slot {change.after!r} is occupied"
                        )
                    new_slot.occupant_serial = serial
                item.last_slot_id = item.slot_id
                item.slot_id = change.after
            else:
                setattr(item, change.field, change.after)
                if change.field == "label_status" and item.slot_id is not None:
                    slot = self.slots.get(item.slot_id)
                    if slot is not None and slot.occupant_serial == serial:
                        slot.label_status = change.after
            item.version += 1

        correction = InventoryCorrection(
            correction_id=correction_id,
            at=at,
            source=source,
            serial=serial,
            reason=reason,
            changes=tuple(change_records),
            event_id=event.event_id,
        )
        self.corrections[correction_id] = correction
        return correction

    def remediate_misassignment(
        self,
        *,
        case_id: str,
        at: str,
        correction: InventoryCorrection,
        wrong_serial: str,
        old_allocation_ref: str,
        rightful_workorder: str,
        rightful_payer: str,
        target_slot_id: Optional[str] = None,
        actor: str = "shift-supervisor",
        note: str = "",
    ) -> RemediationRecord:
        item = self.items.get(wrong_serial)
        if item is None:
            raise PickupError(f"remediation target {wrong_serial!r} is absent")

        quarantine_event = self.log.record(
            EVENT_QUARANTINED,
            at=at,
            actor=actor,
            workorder=item.spec.workorder,
            serial=wrong_serial,
            slot_id=item.slot_id,
            details={
                "case_id": case_id,
                "correction_id": correction.correction_id,
                "old_allocation_ref": old_allocation_ref,
                "reason": "late count found a transposed paper allocation; isolate before restore",
            },
        )
        item.state = QUARANTINED
        item.version += 1

        actions = ["quarantine_wrongly_allocated_specimen"]
        if target_slot_id is not None:
            target_slot = self.slots.get(target_slot_id)
            if target_slot is None:
                raise PickupError(f"unknown remediation slot {target_slot_id!r}")
            if target_slot.occupant_serial is not None and target_slot.occupant_serial != wrong_serial:
                raise CabinetStateError(f"remediation slot {target_slot_id!r} occupied")
            if item.slot_id and item.slot_id != target_slot_id:
                old_slot = self.slots.get(item.slot_id)
                if old_slot is not None and old_slot.occupant_serial == wrong_serial:
                    old_slot.occupant_serial = None
            target_slot.occupant_serial = wrong_serial
            item.last_slot_id = item.slot_id
            item.slot_id = target_slot_id
            actions.append("move_to_rightful_preparation_slot")

        item.allocated_workorder = rightful_workorder
        item.label_workorder = rightful_workorder
        item.label_status = REGISTRATION_CONFIRMED
        item.state = READY_AT_PICKUP
        item.location = target_slot_id or "rightful-pickup-tray"
        item.version += 1
        restored_event = self.log.record(
            EVENT_RESTORED,
            at=at,
            actor=actor,
            workorder=rightful_workorder,
            serial=wrong_serial,
            slot_id=target_slot_id,
            details={
                "case_id": case_id,
                "rightful_workorder": rightful_workorder,
                "rightful_payer": rightful_payer,
                "quarantine_event_id": quarantine_event.event_id,
            },
        )
        final_event = self.log.record(
            EVENT_REMEDIATED,
            at=at,
            actor=actor,
            workorder=rightful_workorder,
            serial=wrong_serial,
            slot_id=target_slot_id,
            details={
                "case_id": case_id,
                "correction_id": correction.correction_id,
                "old_allocation_ref": old_allocation_ref,
                "actions": actions + ["append_new_remediation_record"],
                "note": note,
            },
        )
        record = RemediationRecord(
            case_id=case_id,
            at=at,
            correction_id=correction.correction_id,
            wrong_serial=wrong_serial,
            old_allocation_ref=old_allocation_ref,
            rightful_workorder=rightful_workorder,
            rightful_payer=rightful_payer,
            actions=tuple(actions + ["append_new_remediation_record"]),
            event_id=final_event.event_id,
            note=note,
        )
        self.remediations[case_id] = record
        return record

    # -- conveyor / one-time promised delivery ---------------------------

    def promise_delivery(
        self,
        action_id: str,
        *,
        at: str,
        workorder: str,
        serial: str,
        recipient: str,
        promised_at: str,
        actor: str = "shift-supervisor",
    ) -> DeliveryPromise:
        if action_id in self.promises:
            raise DeliveryError(f"delivery action {action_id!r} already promised")
        item = self.items.get(serial)
        if item is None:
            raise DeliveryError(f"cannot promise delivery for unknown serial {serial!r}")
        belt_id = self.belt.belt_id if self.belt is not None else "NO-BELT"
        promise = DeliveryPromise(
            action_id=action_id,
            workorder=workorder,
            serial=serial,
            recipient=recipient,
            promised_at=promised_at,
            belt_id=belt_id,
        )
        self.promises[action_id] = promise
        self.log.record(
            EVENT_PROMISE,
            at=at,
            actor=actor,
            workorder=workorder,
            serial=serial,
            details={
                "action_id": action_id,
                "recipient": recipient,
                "promised_at": promised_at,
                "belt_id": belt_id,
            },
        )
        return promise

    def execute_delivery_promise(
        self, action_id: str, *, at: str, actor: str = "conveyor-operator"
    ) -> DeliveryExecution:
        promise = self.promises.get(action_id)
        if promise is None:
            raise DeliveryError(f"unknown delivery action {action_id!r}")
        existing = self.executions.get(action_id)
        if existing is not None:
            return replace(existing, already_executed=True)
        if promise.status == "executed":
            execution = DeliveryExecution(
                action_id=promise.action_id,
                workorder=promise.workorder,
                serial=promise.serial,
                executed_at=promise.executed_at or at,
                event_id=promise.event_id or "",
                already_executed=True,
            )
            self.executions[action_id] = execution
            return execution

        item = self.items[promise.serial]
        if item.spec.workorder != promise.workorder:
            raise DeliveryError(
                f"promise {action_id!r} is for {promise.workorder!r}, but specimen "
                f"{promise.serial} belongs to {item.spec.workorder!r}"
            )
        if self.belt is None:
            raise DeliveryError("no conveyor belt is connected to this cabinet")
        if item.state == RELEASED:
            raise CabinetStateError(f"specimen {promise.serial} was already released")

        self.belt.load(promise.serial)
        loaded_event = self.log.record(
            EVENT_CONVEYOR_LOADED,
            at=at,
            actor=actor,
            workorder=promise.workorder,
            serial=promise.serial,
            slot_id=item.slot_id,
            details={"action_id": action_id, "belt_id": self.belt.belt_id, "stage": "intake"},
        )
        if item.slot_id is not None:
            slot = self.slots.get(item.slot_id)
            if slot is not None and slot.occupant_serial == promise.serial:
                slot.occupant_serial = None
                slot.sealed = False
            item.last_slot_id = item.slot_id
            item.slot_id = None
        item.state = ON_CONVEYOR
        item.location = f"conveyor:{self.belt.belt_id}"
        item.version += 1

        self.belt.move_to_pickup()
        arrived_event = self.log.record(
            EVENT_DELIVERY_EXECUTED,
            at=at,
            actor=actor,
            workorder=promise.workorder,
            serial=promise.serial,
            details={
                "action_id": action_id,
                "belt_id": self.belt.belt_id,
                "belt_position": self.belt.position,
                "loaded_event_id": loaded_event.event_id,
            },
        )
        item.state = READY_AT_PICKUP
        item.location = "pickup-tray"
        item.version += 1

        promise.status = "executed"
        promise.executed_at = at
        promise.event_id = arrived_event.event_id
        execution = DeliveryExecution(
            action_id=action_id,
            workorder=promise.workorder,
            serial=promise.serial,
            executed_at=at,
            event_id=arrived_event.event_id,
        )
        self.executions[action_id] = execution
        return execution

    # -- release after actual day-of inventory check ---------------------

    def sign_release(
        self,
        certificate: PickupClearanceCertificate,
        scanned_serial: str,
        *,
        at: str,
        actor: str,
        proxy_id: Optional[str] = None,
        check_id: Optional[str] = None,
        delivery_action_id: Optional[str] = None,
        release_id: Optional[str] = None,
        trusted_headers: Optional[Dict[str, Dict[int, BatchHeader]]] = None,
        recipient: Optional[str] = None,
    ) -> ReleaseReceipt:
        ok, errors = verify_clearance(certificate, trusted_headers)
        if not ok:
            raise ClearanceError("pickup certificate verification failed: " + "; ".join(errors))

        existing = self.releases_by_cert.get(certificate.cert_id)
        if existing is not None:
            if scanned_serial != certificate.specimen_serial:
                self.log.record(
                    EVENT_DENIED,
                    at=at,
                    actor=actor,
                    workorder=certificate.workorder,
                    serial=scanned_serial,
                    details={
                        "cert_id": certificate.cert_id,
                        "reason": "certificate already released another exact scan",
                        "expected_serial": certificate.specimen_serial,
                    },
                )
                raise WrongSpecimenError(
                    f"certificate {certificate.cert_id} already released {existing.serial}"
                )
            return existing

        if scanned_serial != certificate.specimen_serial:
            scanned_item = self.items.get(scanned_serial)
            self.log.record(
                EVENT_DENIED,
                at=at,
                actor=actor,
                workorder=certificate.workorder,
                serial=scanned_serial,
                details={
                    "cert_id": certificate.cert_id,
                    "reason": "serial_mismatch",
                    "expected_serial": certificate.specimen_serial,
                    "model_match": (
                        scanned_item is not None
                        and scanned_item.spec.model == certificate.specimen_model
                    ),
                    "certificate_amount_units": certificate.amount_units,
                    "scanned_settlement_units": (
                        scanned_item.spec.settlement_units if scanned_item else None
                    ),
                    "same_settlement_amount": (
                        scanned_item is not None
                        and scanned_item.spec.settlement_units == certificate.amount_units
                        and certificate.amount_units > 0
                    ),
                },
            )
            raise WrongSpecimenError(
                f"scanned {scanned_serial!r} is not the original specimen "
                f"{certificate.specimen_serial!r} for {certificate.workorder!r}; "
                "same model/amount cannot substitute identities"
            )

        item = self.items.get(scanned_serial)
        if item is None:
            self.log.record(
                EVENT_DENIED,
                at=at,
                actor=actor,
                workorder=certificate.workorder,
                serial=scanned_serial,
                details={"cert_id": certificate.cert_id, "reason": "serial_not_in_cabinet"},
            )
            raise WrongSpecimenError(f"specimen {scanned_serial!r} is not currently in the cabinet")
        if item.state == RELEASED:
            raise CabinetStateError(f"specimen {scanned_serial!r} is already released")
        if item.state == QUARANTINED:
            raise CabinetStateError(f"specimen {scanned_serial!r} is quarantined and cannot be released")

        if proxy_id is not None:
            proxy = self.proxies.get(proxy_id)
            if proxy is None:
                raise ProxyAuthorizationError(f"unknown proxy {proxy_id!r}")
            proxy.validate(at, certificate.workorder, certificate.specimen_serial, actor)
            if proxy.principal != certificate.payer:
                raise ProxyAuthorizationError(
                    f"proxy principal {proxy.principal!r} is not certificate payer {certificate.payer!r}"
                )
            actor_role = "proxy"
            signed_recipient = proxy.principal
        else:
            if actor != certificate.payer:
                raise ProxyAuthorizationError(
                    f"self pickup requires actor {certificate.payer!r}, got {actor!r}; "
                    "register and use a valid proxy for another agent"
                )
            actor_role = "applicant"
            signed_recipient = certificate.payer
        if recipient is not None and recipient != signed_recipient:
            raise ProxyAuthorizationError("recipient does not match the authorised principal")

        if check_id is None:
            check = self.inventory_check(
                f"CHECK-AUTO-{len(self.checks) + 1:04d}", at=at, actor=actor,
                note="immediate day-of-pickup scan",
            )
            check_id = check.check_id
        else:
            check = self.checks.get(check_id)
            if check is None:
                raise InventoryError(f"inventory check {check_id!r} is unknown")
            if check.at[:10] != at[:10]:
                raise InventoryError(
                    "release requires an inventory check performed on the pickup day"
                )
            if not check.has_serial(certificate.specimen_serial):
                raise InventoryError(
                    f"day-of check {check_id!r} does not contain {certificate.specimen_serial!r}"
                )

        execution: Optional[DeliveryExecution] = None
        if delivery_action_id is not None:
            execution = self.execute_delivery_promise(delivery_action_id, at=at, actor=actor)
            if execution.serial != certificate.specimen_serial:
                raise DeliveryError("delivery action is bound to a different specimen")
            item = self.items[certificate.specimen_serial]
            if item.state not in (READY_AT_PICKUP, ON_CONVEYOR):
                raise CabinetStateError(
                    f"delivery left item in unexpected state {item.state!r}"
                )

        resolved_release_id = release_id or f"REL-{len(self.releases) + 1:04d}"
        predicted_event_id = f"EVT-{len(self.log.events) + 1:04d}"
        receipt = ReleaseReceipt(
            release_id=resolved_release_id,
            cert_id=certificate.cert_id,
            workorder=certificate.workorder,
            payer=certificate.payer,
            serial=certificate.specimen_serial,
            model=certificate.specimen_model,
            slot_id=item.slot_id or item.last_slot_id,
            actor=actor,
            actor_role=actor_role,
            recipient=signed_recipient,
            released_at=at,
            inventory_check_id=check_id,
            delivery_action_id=delivery_action_id,
            event_id=predicted_event_id,
        )
        receipt = seal_dataclass(receipt)

        event = self.log.record(
            EVENT_RELEASED,
            at=at,
            actor=actor,
            workorder=certificate.workorder,
            serial=certificate.specimen_serial,
            slot_id=item.slot_id or item.last_slot_id,
            event_id=predicted_event_id,
            details={
                "release_id": receipt.release_id,
                "cert_id": certificate.cert_id,
                "receipt_hash": receipt.receipt_hash,
                "actor_role": actor_role,
                "recipient": signed_recipient,
                "inventory_check_id": check_id,
                "delivery_action_id": delivery_action_id,
                "event_chain_before": len(self.log.events),
            },
        )
        if event.event_id != predicted_event_id:
            raise CabinetStateError("internal event id mismatch")

        item.state = RELEASED
        item.location = "released"
        item.version += 1
        if item.slot_id is not None:
            slot = self.slots.get(item.slot_id)
            if slot is not None and slot.occupant_serial == item.spec.serial:
                slot.occupant_serial = None
                slot.sealed = False
            item.last_slot_id = item.slot_id
            item.slot_id = None
        if self.belt is not None and self.belt.loaded_serial == certificate.specimen_serial:
            self.belt.unload(certificate.specimen_serial)

        self.releases[receipt.release_id] = receipt
        self.releases_by_cert[certificate.cert_id] = receipt
        return receipt

    # -- queries / audit -------------------------------------------------

    def current_for_workorder(self, workorder: str) -> List[CustodyItem]:
        return [
            item for item in self.items.values()
            if item.spec.workorder == workorder
            or item.label_workorder == workorder
            or item.allocated_workorder == workorder
        ]

    def same_type_inventory(self, model: str) -> List[CustodyItem]:
        return [item for item in self.items.values() if item.spec.model == model]

    def verify_event_chain(self) -> bool:
        return self.log.verify_chain()

    def snapshot(self) -> Dict[str, Any]:
        """JSON-safe projection for an audit transcript."""
        return {
            "cabinet_id": self.cabinet_id,
            "slots": [asdict(slot) for slot in self.slots.values()],
            "items": [
                {
                    "spec": asdict(item.spec),
                    "state": item.state,
                    "slot_id": item.slot_id,
                    "last_slot_id": item.last_slot_id,
                    "sealed": item.sealed,
                    "location": item.location,
                    "label_workorder": item.label_workorder,
                    "label_status": item.label_status,
                    "allocated_workorder": item.allocated_workorder,
                    "version": item.version,
                }
                for item in sorted(self.items.values(), key=lambda i: i.spec.serial)
            ],
            "checks": {k: asdict(v) for k, v in self.checks.items()},
            "corrections": {k: asdict(v) for k, v in self.corrections.items()},
            "proxies": {k: asdict(v) for k, v in self.proxies.items()},
            "shift_handovers": {k: asdict(v) for k, v in self.shift_handovers.items()},
            "promises": {k: asdict(v) for k, v in self.promises.items()},
            "releases": {k: asdict(v) for k, v in self.releases.items()},
            "remediations": {k: asdict(v) for k, v in self.remediations.items()},
            "belt": asdict(self.belt) if self.belt is not None else None,
            "events": [asdict(event) for event in self.log.events],
            "event_chain_valid": self.verify_event_chain(),
        }

    def _same_model(self, serial: str, model: str) -> bool:
        item = self.items.get(serial)
        return item is not None and item.spec.model == model
