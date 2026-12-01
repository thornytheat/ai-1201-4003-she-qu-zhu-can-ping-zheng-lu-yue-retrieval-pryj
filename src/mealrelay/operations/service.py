"""Project durable operational confirmations onto a rollback-restored view.

The rollback restores the target generation's catalogue document.  Stop-sale
verdicts are tombstones that must survive that restore; resume-supply verdicts
are content-bound: the confirmation only governs the exact dishes it was
checked against.  Matching by stall id alone would attach a fresh resume
confirmation to old, unverified dishes, so every resume is checked against a
content digest (or the carried verified card) before the stall is allowed to
serve.
"""

from collections import Counter
from dataclasses import dataclass, replace

from ..domain import MealShiftView, canonical, fingerprint, terms
from .contracts import (
    DECISION_BINDING_DENIED,
    DECISION_MISMATCH_DENIED,
    DECISION_RESUME_MATCHED,
    DECISION_RESUME_RETAINED,
    DECISION_RESUME_UNBOUND,
    DECISION_STOP_HONOURED,
    REASON_MISMATCH,
    REASON_NO_BINDING,
    REASON_RESUME_MATCHED,
    REASON_RESUME_MENU,
    REASON_STOP,
    RESUME_SUPPLY,
    STOP_SALE,
    Confirmation,
    menu_digest,
)


def event_dict(event):
    if isinstance(event, Confirmation):
        return event.to_dict()
    return dict(event)


def posting_for(card):
    """Rebuild the materialised term triple used by counter_feed selection."""
    fields = (card.get('label', ''), card.get('text', ''), ' '.join(card.get('tags', []) or []))
    return [list(terms(text)) for text in fields]


def annotate(card, event, decision):
    meta = dict(card.get('meta') or {})
    meta['_confirmation'] = {
        'id': event.get('id'),
        'kind': event.get('kind'),
        'at': event.get('at'),
        'decision': decision,
    }
    return dict(card, meta=meta)


@dataclass(frozen=True)
class OperationOverlay:
    frame: MealShiftView
    denials: dict
    verdicts: tuple
    identity: str
    active: tuple

    def as_report(self):
        return {'identity': self.identity, 'denials': dict(self.denials),
                'verdicts': list(self.verdicts), 'active_events': len(self.active)}


def evaluate_confirmations(data, events, at, card_resolver=None):
    """Return a projected frame and the per-confirmation verdicts."""
    ordered = [event_dict(event) for event in events]
    active = tuple(event for event in ordered if int(event.get('at', 0)) <= at)

    effective = {}
    for row in data.get('records', []) or []:
        if isinstance(row, dict) and str(row.get('id', '')).strip():
            effective[str(row['id']).strip()] = row
    postings = dict(data.get('postings', {}) or {})
    clocks = dict(data.get('clocks', {}) or {})

    blocked = {}
    verdicts = []

    def verdict(event, decision, valid, reason_code, **detail):
        item = {
            'confirmation_id': event.get('id'),
            'stall': event.get('stall'),
            'kind': event.get('kind'),
            'at': event.get('at'),
            'valid_after_rollback': bool(valid),
            'decision': decision,
            'reason_code': reason_code,
            'reason': event.get('reason', ''),
            'detail': detail,
        }
        verdicts.append(item)
        return item

    for event in active:
        stall = str(event['stall']).strip()
        kind = event.get('kind')
        moment = int(event.get('at', at))

        if kind == STOP_SALE:
            restored_present = any(
                isinstance(row, dict) and str(row.get('id', '')).strip() == stall
                for row in data.get('records', []) or [])
            effective.pop(stall, None)
            postings.pop(stall, None)
            clocks[stall] = moment
            blocked[stall] = REASON_STOP
            verdict(event, DECISION_STOP_HONOURED, True, REASON_STOP,
                    restored_record_present=restored_present,
                    note='confirmed stop-sale remains authoritative after rollback')
            continue

        if kind != RESUME_SUPPLY:
            # Unknown future kinds are ignored by the overlay but recorded.
            verdict(event, 'ignored-unknown-kind', False, 'unknown-confirmation-kind')
            continue

        blocked.pop(stall, None)
        current = effective.get(stall)
        carried = event.get('record') if isinstance(event.get('record'), dict) else None
        binding = event.get('menu_digest')

        if carried is not None:
            card = dict(carried, id=stall)
            confirmed_digest = menu_digest(card)
            if binding and binding != confirmed_digest:
                # decode() normally prevents this; keep the guard explicit.
                verdict(event, DECISION_MISMATCH_DENIED, False, REASON_MISMATCH,
                        expected_digest=binding, confirmed_digest=confirmed_digest)
                effective.pop(stall, None)
                postings.pop(stall, None)
                blocked[stall] = REASON_MISMATCH
                continue
            restored_digest = menu_digest(current) if current is not None else None
            effective[stall] = annotate(card, event, DECISION_RESUME_RETAINED)
            postings[stall] = posting_for(card)
            clocks[stall] = int(card.get('updated', card.get('begin', moment)) or moment)
            verdict(event, DECISION_RESUME_RETAINED, True, REASON_RESUME_MENU,
                    menu_changed=restored_digest is not None and restored_digest != confirmed_digest,
                    restored_digest=restored_digest, confirmed_digest=confirmed_digest,
                    verified_content='carried-record')
            continue

        if binding:
            current_digest = menu_digest(current) if current is not None else None
            if current is not None and current_digest == binding:
                effective[stall] = annotate(current, event, DECISION_RESUME_MATCHED)
                verdict(event, DECISION_RESUME_MATCHED, True, REASON_RESUME_MATCHED,
                        restored_digest=current_digest, confirmed_digest=binding,
                        menu_changed=False, verified_content='restored-record')
                continue

            recovered = card_resolver(stall, binding, at) if card_resolver else None
            if recovered is not None:
                card = dict(recovered)
                effective[stall] = annotate(card, event, DECISION_RESUME_RETAINED)
                postings[stall] = posting_for(card)
                clocks[stall] = int(card.get('updated', card.get('begin', moment)) or moment)
                verdict(event, DECISION_RESUME_RETAINED, True, REASON_RESUME_MENU,
                        menu_changed=True, restored_digest=current_digest,
                        confirmed_digest=binding, verified_content='edition-history',
                        recovered_from=recovered.get('_edition'))
                continue

            effective.pop(stall, None)
            postings.pop(stall, None)
            blocked[stall] = REASON_MISMATCH
            verdict(event, DECISION_MISMATCH_DENIED, False, REASON_MISMATCH,
                    menu_changed=current_digest is not None,
                    restored_digest=current_digest, confirmed_digest=binding,
                    note='new resume confirmation cannot be bound to unverified rolled-back dishes')
            continue

        # Bare resume without a content binding: the rollback target is the
        # trusted good catalogue, so the restored card keeps serving.  A stall
        # absent from the snapshot cannot be resurrected by an unbound verdict.
        if current is None:
            effective.pop(stall, None)
            postings.pop(stall, None)
            blocked[stall] = REASON_NO_BINDING
            verdict(event, DECISION_BINDING_DENIED, False, REASON_NO_BINDING,
                    note='resume confirmation carries no verifiable menu and the snapshot lacks the stall')
        else:
            effective[stall] = annotate(current, event, DECISION_RESUME_UNBOUND)
            verdict(event, DECISION_RESUME_UNBOUND, True, REASON_RESUME_MATCHED,
                    restored_digest=menu_digest(current), confirmed_digest=None,
                    menu_changed=False, verified_content='restored-catalogue-unbound')

    denials = Counter(blocked.values())
    projected = {
        **data,
        'records': [effective[key] for key in sorted(effective)],
        'postings': postings,
        'clocks': clocks,
        'operation_verdicts': verdicts,
        'operation_denials': dict(denials),
    }
    identity = fingerprint(canonical({'rule': 'operations-overlay-v1', 'events': list(active)}))
    return projected, dict(denials), tuple(verdicts), identity, active


def apply_overlay(frame, events, at, card_resolver=None):
    projected, denials, verdicts, identity, active = evaluate_confirmations(
        frame.data, events, at, card_resolver)
    overlay_frame = replace(frame, data=projected)
    return OperationOverlay(overlay_frame, denials, verdicts, identity, active)
