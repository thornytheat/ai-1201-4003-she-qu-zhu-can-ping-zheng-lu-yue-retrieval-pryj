from pathlib import Path
from dataclasses import replace
import json
import time
from collections import Counter

from .domain import VoucherClerk, InputError, RevisionConflict, fingerprint, canonical, integer, object_value, rows, wording
from .ledger import CanteenJournal
from .operations import apply_overlay, decode_many
from .voucher_intake import service as intake
from .counter_feed import service as sources
from .meal_channels import service as recall
from .stock_withdrawals import service as gate
from .lunch_mix import service as order
from .handoff_board import service as dispatch


class LunchDesk:
    def __init__(self, storage, clock=None):
        self.store = CanteenJournal(storage)
        self.clock = clock or (lambda: int(time.time()))

    def publish(self, envelope):
        submitted = object_value(envelope, 'publication')
        at = integer(submitted.get('effective', self.clock()), 'effective')
        expected = integer(submitted.get('expected_cursor'), 'expected_cursor')
        changes = object_value(submitted.get('patch'), 'patch')
        # Operational confirmations are parsed up front so a bad verdict fails
        # the request before the release cursor advances; they are kept in the
        # durable operations ledger rather than inside the versioned snapshot.
        published_confirmations = decode_many(changes.get('confirmations')) \
            if isinstance(changes.get('confirmations'), list) else []
        confirmation_dicts = [item.to_dict() for item in published_confirmations]
        conflict = self.store.operational_conflict(confirmation_dicts)
        if conflict is not None:
            raise InputError(f"confirmation {conflict} was already recorded with different content")
        frame = self.store.publish(expected,at, lambda state: sources.assemble(state,changes,at))
        result = {'cursor':frame.service_revision.cursor,'generation':frame.service_revision.generation, 'digest':frame.service_revision.digest,
                  'quarantined':sources.quarantine_summary(frame)}
        if confirmation_dicts:
            result['confirmations'] = self.store.add_operational_events(
                confirmation_dicts, ingested_at=at)
        return result

    def seed(self, fixture):
        if not self.store.status()['cursor']:
            initial = {'expected_cursor':0,'effective':fixture['effective'],'patch':fixture['initial']}
            try:
                self.publish(initial)
            except RevisionConflict:
                if not self.store.status()['cursor']:
                    raise
        return self.store.status()

    @staticmethod
    def _rollback_request(request):
        # The entry contract is the rollback object itself; tolerate an optional
        # {"rollback": {...}} envelope as well.
        if isinstance(request.get('rollback'), dict) and not (
                'expected_cursor' in request or 'generation' in request):
            return request['rollback']
        return request

    def rollback(self, envelope):
        request = self._rollback_request(object_value(envelope, 'rollback'))
        expected = integer(request.get('expected_cursor', request.get('expected')),
                           'expected_cursor')
        at = integer(request.get('effective', self.clock()), 'effective')
        target = integer(request.get('generation', request.get('target_generation', request.get('target'))),
                         'generation', 1)
        explicit_key = request.get('idempotency_key') or request.get('request_key') \
            or request.get('dedup_key') or request.get('idem_key')
        if explicit_key is not None and str(explicit_key).strip():
            request_key = 'explicit:' + wording(explicit_key, 'idempotency key', 120)
        else:
            # Same request bytes/values retry -> same key -> original receipt.
            request_key = 'fingerprint:' + fingerprint(canonical(request))
        raw_confirmations = (request.get('confirmations') or request.get('confirmation')
                             or request.get('operations') or request.get('operational_events')
                             or request.get('operational_confirmations')
                             or request.get('verdicts') or request.get('decisions')
                             or request.get('events') or request.get('ops')
                             or request.get('confirm') or request.get('confirms'))
        confirmations = [item.to_dict() for item in decode_many(raw_confirmations)]
        response, _replayed = self.store.rollback_request(
            request_key, expected, at, target,
            confirmations=confirmations, ingested_at=self.clock())
        return response

    def confirm(self, envelope):
        """Record durable stop-sale / resume-supply confirmations."""
        parsed = [item.to_dict() for item in decode_many(envelope)]
        summary = self.store.add_operational_events(parsed, ingested_at=self.clock())
        return {'events': parsed, **summary}

    def operations_snapshot(self, at=None):
        point = self.clock() if at is None else integer(at, 'operations view time')
        frame, _head = self.store.frame(point)
        events = self.store.operational_events(point)
        overlay = apply_overlay(
            frame, events, point,
            card_resolver=lambda stall, digest, when: self.store.find_verified_card(stall, digest, when))
        return {'at': point, 'cursor': frame.service_revision.cursor,
                'generation': frame.service_revision.generation,
                'all_events': self.store.operational_events(),
                'active': overlay.as_report()}

    def _read(self, raw, actor):
        envelope = object_value(raw, 'request')
        now = self.clock()
        at = integer(envelope.get('at', now), 'as-of time')
        if not actor.operator and at != now:
            raise InputError('only operators can replay a historical or future view')
        frame, head = self.store.frame(at)
        visibility = fingerprint((actor.key, sorted(actor.roles), actor.operator))
        session = wording(envelope.get('session', ''),'session',80)
        turn = integer(envelope.get('turn',0),'turn')
        anchor = ''
        if frame.service_revision.cursor == head and session and turn:
            anchor = self.store.contextual_hint(actor.key,session,turn,head,visibility)
        query = intake.preflight(envelope,actor,frame,now,anchor)
        # Durable operational verdicts are projected over the restored edition.
        events = self.store.operational_events(at)
        overlay = apply_overlay(
            frame, events, at,
            card_resolver=lambda stall, digest, when: self.store.find_verified_card(stall, digest, when))
        frame = replace(overlay.frame, data={**overlay.frame.data, 'operation_identity': overlay.identity})
        entry = sources.resolve(frame,query)
        admitted, denials = gate.filter_records(query,entry,frame)
        if overlay.denials:
            attributed = Counter(denials)
            attributed.update(overlay.denials)
            denials = dict(attributed)
        offers = recall.retrieve(query,entry,admitted,frame)
        return query, frame, entry, admitted, denials, offers, visibility, overlay

    def decide(self, raw, actor):
        query, frame, entry, admitted, denials, offers, visibility, overlay = self._read(raw, actor)
        choice = order.rank(query,offers,entry,frame)
        overview = recall.compare_recall(query,offers)
        overview['index_digest'] = recall.index_identity(entry,admitted)
        payload, next_anchor = dispatch.finalize(query,choice,entry,frame,overview,denials)
        request_id = dispatch.receipt_identity(
            raw,query,entry.service_revision,frame.data.get('operation_identity',''))
        receipt = dispatch.seal_receipt(payload,request_id)
        next_turn = (query.session,query.turn,visibility,next_anchor) if query.session else None
        return self.store.record(actor.key,request_id,entry.service_revision,receipt,next_turn)

    def batch(self, body, actor):
        submitted = rows(body, 'queries', 30)
        if any(not isinstance(row, dict) or row.get('session') for row in submitted):
            raise InputError('batch requires independent query objects')
        # Pin the server clock once for the batch. Every row still computes its own
        # candidate features, permission set and term contributions.
        point = self.clock()
        fixed = LunchDesk.__new__(LunchDesk)
        fixed.store = self.store
        fixed.clock = lambda: point
        replies = [fixed.decide(request, actor) for request in submitted]
        return {'results':replies,'reconciliation':dispatch.replay_summary(replies)}

    def diagnostics(self, raw, actor):
        if not actor.operator:
            raise InputError('diagnostics require operator role')
        query, frame, state, allowed, denials, offers, _visibility, overlay = self._read(raw,actor)
        assigned = order.rank(query,offers,state,frame)
        gate_info = gate.inspect_gate(query,state,frame)
        gate_info['active_withdrawals'] = gate.hold_overview(frame,query.at)
        gate_info['totals'] = gate.exclusion_counts(state,allowed,denials)
        return {'intake':intake.inspect(raw,actor,frame,query.at),'source':sources.inventory(frame,query),
                'gate':gate_info,'recall':recall.diagnose(query,state,allowed,frame),
                'ranking':order.explain_order(offers,assigned,query.limit),
                'operations': overlay.as_report(),
                'released_cursor':frame.service_revision.cursor}


def fixture_at(source):
    data = json.loads(Path(source).read_text(encoding='utf-8'))
    return object_value(data, 'demonstration data')


def sample_actor(data):
    return VoucherClerk(data['actor'],frozenset(data['roles']),True)
