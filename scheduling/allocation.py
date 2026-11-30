"""Quantity-based reservation capacity for a laboratory time slot.

Reservations reserve a NUMBER of PCs in a lab for a time slot; they never pin
PC numbers. Which physical PC a person gets is decided at check-in (any PC
that is serviceable, Online with a current agent heartbeat and free — see
labs.pc_state.checkin_ready and labs.views._verify_reservation_and_check_in).

The Lab row MUST be locked with select_for_update() inside a transaction
before calling allocation_plan() for approval, session edit, roster
generation or a cloud proposal, and the Session must be written inside that
same transaction. Locking serializes every booking for a room on
MariaDB/MySQL, so two concurrent approvals can never both take the last
units of capacity.

SessionPCAllocation rows written before this rule (pinned PCs) are kept as
history only: they no longer restrict check-in and are no longer created.
"""
from labs.models import PC
from labs.pc_state import reservable
from scheduling.models import Session

SHARED_TYPES = ('walk_in', 'override')


def eligible_pc_ids(lab):
    """Registered PCs still qualify when powered off, Agent offline or in use NOW.

    Future commitments are determined by scheduled time overlap, not current
    electricity/network status (labs.pc_state.reservable). Unusable PCs are
    excluded: Under maintenance, an open issue that blocks use, a restriction
    with no record behind it, or a System unit that is Missing / For
    disposal / Retired / Disposed. Who can actually sit at a PC is decided at
    check-in (labs.pc_state.checkin_ready), not here.
    """
    return list(reservable(PC.objects.filter(lab=lab)).order_by('pk').values_list('pk', flat=True))


def overlapping_sessions(lab, date, start_time, end_time, exclude_session_pk=None):
    """Approved sessions in this lab whose time overlaps the slot (touching
    end/start times do not overlap)."""
    qs = Session.objects.filter(lab=lab, date=date, start_time__lt=end_time, end_time__gt=start_time)
    if exclude_session_pk:
        qs = qs.exclude(pk=exclude_session_pk)
    return qs


def allocation_plan(lab, date, start_time, end_time, requester_type,
                    requested_count=0, exclude_session_pk=None):
    """Capacity for one slot, by quantity.

    total      reservable PCs in the lab (connection status ignored)
    reserved   PCs already committed in the slot: an overlapping class /
               individual / group booking takes the whole room; each
               overlapping Walk-in / Override takes its granted pcs_requested
    available  total - reserved (never below 0: a PC that went into
               maintenance after approval can leave a slot over-committed;
               existing reservations are kept, check-in hands out what is
               actually serviceable)
    granted    Walk-in / Override: min(requested, available) — the existing
               partial-allocation rule; whole-room bookings: available
    """
    total = len(eligible_pc_ids(lab))
    overlapping = list(overlapping_sessions(lab, date, start_time, end_time, exclude_session_pk)
                       .only('pk', 'requester_type', 'pcs_requested'))
    if any(s.requester_type not in SHARED_TYPES for s in overlapping):
        reserved = total
    else:
        reserved = sum(max(s.pcs_requested, 0) for s in overlapping)
    available = max(total - reserved, 0)
    if requester_type in SHARED_TYPES:
        granted = min(max(0, requested_count or 0), available)
    else:
        granted = available
    return {
        'total': total,
        'reserved': min(reserved, total),
        'available': available,
        'granted': granted,
    }
