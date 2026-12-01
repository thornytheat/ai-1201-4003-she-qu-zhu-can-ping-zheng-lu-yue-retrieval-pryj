"""Ticket: lunch catalogue mis-send recovery via the rollback entry.

Covers the recovery contract from the incident narrative:

* rollback restores the last good voucher-redeemable catalogue generation;
* confirmations of stopped sales are durable tombstones and never resurrect
  with the restored snapshot;
* the same rollback request retried returns the original result and appends
  no publication history;
* replaying the original request at the original time reproduces the guidance;
* a post-mis-send resume confirmation that changed dishes is content-bound:
  the system decides whether it still governs the rolled-back card and keeps
  serving only the verified menu (carried record or edition-history match),
  otherwise withholds the stall with a mismatch reason.
"""

from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.error import HTTPError
from urllib.request import Request, build_opener, ProxyHandler
import json
import unittest

from mealrelay.domain import InputError, VoucherClerk
from mealrelay.engine import LunchDesk
from mealrelay.api import server, ticket
from mealrelay.operations.contracts import Confirmation, decode_many, menu_digest

CLOCK = 12000
SEED_EFFECTIVE = 9600
MISTAKE_EFFECTIVE = 11000
ROLLBACK_EFFECTIVE = 12000


def make_card(cid, label, text, tags, counter, *, price=600, subsidy=300,
              capacity=10, reserved=1, begin=9600, until=21600, updated=9950,
              distance=40, zone='east-loop', handles=('low-salt',), channels=('pickup',)):
    return {
        'id': cid,
        'label': label,
        'group': 'group-' + cid,
        'text': text,
        'tags': list(tags),
        'roles': [],
        'begin': begin,
        'until': until,
        'updated': updated,
        'meta': {
            'capacity': capacity,
            'reserved': reserved,
            'buffer': 0,
            'handles': list(handles),
            'channels': list(channels),
            'counter': counter,
            'price_cents': price,
            'subsidy_cents': subsidy,
            'lead_seconds': 0,
            'zone': zone,
            'distance': distance,
        },
    }


def lunch_request(at=None):
    request = {
        'text': 'congee porridge',
        'limit': 10,
        'context': {
            'zone': 'east-loop',
            'channel': 'pickup',
            'requested': 1,
            'budget_cents': 2000,
            'collect_before': 19000,
        },
    }
    if at is not None:
        request['at'] = at
    return request


def narrative_cards():
    return [
        make_card('stall-a', 'Morning congee box', 'Rice congee porridge with low salt',
                  ['congee', 'porridge', 'low-salt'], 'East Gate Counter'),
        make_card('stop-stall', 'Old noodle congee stall', 'Congee porridge lunch box',
                  ['congee', 'porridge'], 'Old Noodle Hut', price=520, subsidy=260),
        make_card('resume-stall', 'Old plain congee', 'Plain congee porridge old menu',
                  ['congee', 'porridge'], 'Riverside Old Counter', price=500, subsidy=200),
        make_card('mismatch-stall', 'Mismatch congee stall', 'Congee porridge old dishes',
                  ['congee', 'porridge'], 'Mismatch Hut', price=510, subsidy=210),
    ]


def resumed_card():
    return make_card(
        'resume-stall', 'New pumpkin congee box', 'New pumpkin congee porridge with low salt',
        ['congee', 'porridge', 'pumpkin', 'low-salt'], 'Riverside Resumed Counter',
        price=620, subsidy=320, capacity=8, reserved=2, begin=11800, updated=11800)


class RollbackScenario(unittest.TestCase):
    def setUp(self):
        self.scratch = TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        self.path = Path(self.scratch.name) / 'desk.sqlite'
        self.desk = LunchDesk(self.path, lambda: CLOCK)
        self.actor = VoucherClerk('meal-desk', frozenset(['meal-admin']), True)
        self.desk.seed({'effective': SEED_EFFECTIVE,
                        'initial': {'records': narrative_cards(), 'config': {}}})
        self.request = lunch_request()

    def publish_mistake(self):
        # The mistaken lunch catalogue publication replaces the good index.
        return self.desk.publish({
            'expected_cursor': 1,
            'effective': MISTAKE_EFFECTIVE,
            'patch': {'records': [make_card('wrong-catalog', 'Mistaken lunch catalogue',
                                           'Wrong congee porridge', ['congee', 'porridge'],
                                           'Wrong Desk')]},
        })

    def rollback_request(self, expected_cursor=2, *, key='rollback-narrative-001',
                         include_confirmations=True):
        confirmations = [
            {'id': 'cf-stop-1', 'kind': 'stop-sale', 'stall': 'stop-stall', 'at': 11500,
             'reason': 'confirmed stop-sale after the mis-send'},
            {'id': 'cf-resume-1', 'kind': 'resume-supply', 'stall': 'resume-stall', 'at': 11800,
             'reason': 'resumed with a changed menu', 'record': resumed_card()},
            {'id': 'cf-mismatch-1', 'kind': 'resume-supply', 'stall': 'mismatch-stall',
             'at': 11850, 'reason': 'resume confirmed against a new menu digest only',
             'menu_digest': 'a' * 64},
        ]
        request = {'expected_cursor': expected_cursor, 'effective': ROLLBACK_EFFECTIVE,
                   'generation': 1}
        if key is not None:
            request['idempotency_key'] = key
        if include_confirmations:
            request['confirmations'] = confirmations
        return request

    def test_full_recovery_verdicts_and_guidance(self):
        # Baseline guidance from the good catalogue before the mis-send.
        normal = self.desk.decide(self.request, self.actor)
        self.assertEqual({item['id'] for item in normal['items']},
                         {'stall-a', 'stop-stall', 'resume-stall', 'mismatch-stall'})

        mistake = self.publish_mistake()
        mistaken = self.desk.decide(self.request, self.actor)
        self.assertEqual([item['id'] for item in mistaken['items']], ['wrong-catalog'])

        rb = self.desk.rollback(self.rollback_request(mistake['cursor']))
        self.assertEqual(rb['cursor'], 3)
        self.assertEqual(rb['generation'], 1)
        with self.desk.store.connect() as db:
            seed_digest = db.execute('SELECT fingerprint FROM editions WHERE view_id=1').fetchone()[0]
            notice_count = db.execute('SELECT COUNT(*) FROM notices').fetchone()[0]
            replay_rows = db.execute('SELECT COUNT(*) FROM rollback_requests').fetchone()[0]
        self.assertEqual(rb['digest'], seed_digest)
        self.assertEqual(notice_count, 3)
        self.assertEqual(replay_rows, 1)

        verdicts = {v['stall']: v for v in rb['confirmations']}
        self.assertTrue(verdicts['stop-stall']['valid_after_rollback'])
        self.assertEqual(verdicts['stop-stall']['decision'], 'stop-sale-honoured')
        self.assertTrue(verdicts['resume-stall']['valid_after_rollback'])
        self.assertEqual(verdicts['resume-stall']['decision'], 'resume-verified-menu-retained')
        self.assertTrue(verdicts['resume-stall']['detail']['menu_changed'])
        self.assertFalse(verdicts['mismatch-stall']['valid_after_rollback'])
        self.assertEqual(verdicts['mismatch-stall']['decision'], 'resume-menu-mismatch-denied')
        self.assertEqual(verdicts['mismatch-stall']['reason_code'],
                         'resume-confirmation-content-mismatch')

        restored = self.desk.decide(self.request, self.actor)
        self.assertEqual(restored['status'], 'offer-lunch-handoff')
        served = {item['id']: item for item in restored['items']}
        self.assertEqual(set(served), {'stall-a', 'resume-stall'})
        # The retained overlay is the VERIFIED NEW menu, never the old card.
        self.assertEqual(served['resume-stall']['counter'], 'Riverside Resumed Counter')
        self.assertEqual(restored['exclusions'].get('confirmed-stop-sale'), 1)
        self.assertEqual(restored['exclusions'].get('resume-confirmation-content-mismatch'), 1)
        receipt_verdicts = {v['stall']: v['decision']
                            for v in restored['operation_confirmations']}
        self.assertEqual(receipt_verdicts['stop-stall'], 'stop-sale-honoured')
        self.assertEqual(receipt_verdicts['resume-stall'], 'resume-verified-menu-retained')

        diagnostics = self.desk.diagnostics(self.request, self.actor)
        labels = {row['id']: row['label'] for row in diagnostics['ranking']['results']}
        self.assertEqual(labels['resume-stall'], 'New pumpkin congee box')
        self.assertNotIn('stop-stall', labels)
        self.assertEqual(diagnostics['operations']['denials'],
                         {'confirmed-stop-sale': 1, 'resume-confirmation-content-mismatch': 1})

    def test_same_rollback_request_retry_is_original_result_without_new_record(self):
        self.publish_mistake()
        request = self.rollback_request()
        first = self.desk.rollback(deepcopy(request))
        timeline_after_first = self.desk.store.timeline()
        self.assertEqual(len(timeline_after_first), 3)

        retry = self.desk.rollback(deepcopy(request))
        self.assertEqual(retry, first)
        timeline_after_retry = self.desk.store.timeline()
        self.assertEqual(timeline_after_retry, timeline_after_first)
        with self.desk.store.connect() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM notices').fetchone()[0], 3)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM rollback_requests').fetchone()[0], 1)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM operational_events').fetchone()[0], 3)

        # A genuinely different rollback request against the moved cursor is stale.
        stale = self.rollback_request(key='a-different-key')
        with self.assertRaisesRegex(InputError, 'expected cursor 2, current 3'):
            self.desk.rollback(stale)

    def test_idempotent_rollback_survives_restart_and_replay_guidance_is_stable(self):
        self.publish_mistake()
        request = self.rollback_request(key='restart-key')
        first = self.desk.rollback(request)
        restored = self.desk.decide(self.request, self.actor)

        restarted = LunchDesk(self.path, lambda: CLOCK)
        retry = restarted.rollback(deepcopy(request))
        self.assertEqual(retry, first)
        restarted_guidance = restarted.decide(self.request, self.actor)
        self.assertEqual(restarted_guidance, restored)
        self.assertEqual(len(restarted.store.timeline()), 3)

    def test_confirmations_via_separate_entry_and_edition_history_recovery(self):
        self.publish_mistake()
        # Confirmations arrive through the dedicated operational entry before
        # the rollback request; the rollback body carries no verdicts.
        summary = self.desk.confirm([
            {'id': 'cf-stop-separate', 'kind': 'stop-sale', 'stall': 'stop-stall', 'at': 11500},
            {'id': 'cf-mismatch-separate', 'kind': 'resume-supply', 'stall': 'mismatch-stall',
             'at': 11850, 'menu_digest': 'b' * 64},
        ])
        self.assertEqual((summary['recorded'], summary['duplicates'], summary['total']), (2, 0, 2))
        repeat = self.desk.confirm([
            {'id': 'cf-stop-separate', 'kind': 'stop-sale', 'stall': 'stop-stall', 'at': 11500},
        ])
        self.assertEqual((repeat['recorded'], repeat['duplicates']), (0, 1))

        rb = self.desk.rollback({'expected_cursor': 2, 'effective': ROLLBACK_EFFECTIVE,
                                 'generation': 1, 'idempotency_key': 'separate-entry-rb'})
        verdicts = {v['stall']: v for v in rb['confirmations']}
        self.assertTrue(verdicts['stop-stall']['valid_after_rollback'])
        self.assertFalse(verdicts['mismatch-stall']['valid_after_rollback'])

        decision = self.desk.decide(self.request, self.actor)
        self.assertEqual(set(item['id'] for item in decision['items']),
                         {'stall-a', 'resume-stall'})
        self.assertEqual(decision['exclusions'].get('confirmed-stop-sale'), 1)
        self.assertEqual(decision['exclusions'].get('resume-confirmation-content-mismatch'), 1)

    def test_confirmations_can_ride_a_publication_patch(self):
        self.publish_mistake()
        published = self.desk.publish({
            'expected_cursor': 2,
            'effective': 11950,
            'patch': {'confirmations': [
                {'id': 'cf-via-publication', 'kind': 'stop-sale',
                 'stall': 'mismatch-stall', 'at': 11900}]},
        })
        self.assertEqual(published['confirmations']['recorded'], 1)
        self.assertEqual(self.desk.store.count_operational_events(), 1)
        rb = self.desk.rollback({'expected_cursor': 3, 'effective': ROLLBACK_EFFECTIVE,
                                'generation': 1, 'idempotency_key': 'publication-rb'})
        verdict = next(v for v in rb['confirmations'] if v['stall'] == 'mismatch-stall')
        self.assertEqual(verdict['decision'], 'stop-sale-honoured')
        self.assertTrue(verdict['detail']['restored_record_present'])

    def test_resume_binding_recovers_verified_menu_from_later_edition(self):
        # The mistaken catalogue is edition 2; the changed-menu resupply is
        # published afterwards as edition 3.  The confirmation only carries the
        # content digest.  Rollback to edition 1 must adopt the digest-matching
        # verified card instead of binding the confirmation to the old card or
        # dropping the resumed stall.
        self.publish_mistake()
        new_menu = resumed_card()
        binding = menu_digest(new_menu)
        self.desk.publish({
            'expected_cursor': 2,
            'effective': 11900,
            'patch': {'changes': [{'id': 'resume-stall', 'at': 11800,
                                   'action': 'upsert', 'record': new_menu}]},
        })
        self.desk.confirm([
            {'id': 'cf-stop-history', 'kind': 'stop-sale', 'stall': 'stop-stall', 'at': 11600},
            {'id': 'cf-resume-history', 'kind': 'resume-supply', 'stall': 'resume-stall',
             'at': 11900, 'menu_digest': binding},
        ])
        rb = self.desk.rollback({'expected_cursor': 3, 'effective': ROLLBACK_EFFECTIVE,
                                 'generation': 1, 'idempotency_key': 'history-rb'})
        resume_verdict = next(v for v in rb['confirmations'] if v['stall'] == 'resume-stall')
        self.assertTrue(resume_verdict['valid_after_rollback'])
        self.assertEqual(resume_verdict['decision'], 'resume-verified-menu-retained')
        self.assertEqual(resume_verdict['detail']['verified_content'], 'edition-history')
        self.assertEqual(resume_verdict['detail']['recovered_from'], 3)

        decision = self.desk.decide(self.request, self.actor)
        served = {item['id']: item['counter'] for item in decision['items']}
        self.assertEqual(served['resume-stall'], 'Riverside Resumed Counter')
        self.assertNotIn('stop-stall', served)

    def test_original_time_replay_reproduces_pre_incident_guidance(self):
        old_request = lunch_request(at=10500)
        early = self.desk.decide(old_request, self.actor)
        self.assertEqual(set(item['id'] for item in early['items']),
                         {'stall-a', 'stop-stall', 'resume-stall', 'mismatch-stall'})

        self.publish_mistake()
        self.desk.rollback(self.rollback_request(key='replay-key'))
        # Same inputs at the original time: temporal frame and event clipping
        # restore the pre-incident view, and the sealed receipt is reproduced.
        replay = self.desk.decide(dict(old_request), self.actor)
        self.assertEqual(replay, early)

        diagnostics = self.desk.diagnostics(dict(old_request), self.actor)
        self.assertEqual(diagnostics['operations']['active_events'], 0)
        labels = {row['id']: row['label'] for row in diagnostics['ranking']['results']}
        self.assertEqual(labels['stop-stall'], 'Old noodle congee stall')
        self.assertEqual(labels['resume-stall'], 'Old plain congee')


class TestConfirmationContracts(unittest.TestCase):
    def test_kind_aliases_and_change_shaped_events(self):
        chinese = Confirmation.decode({'id': 'c1', 'kind': '停售', 'stall': 'x1', 'at': 10})
        self.assertEqual(chinese.kind, 'stop-sale')
        self.assertEqual(chinese.id, 'c1')
        resume = Confirmation.decode({'kind': '复供', 'stall_id': 'x2', 'at': 11})
        self.assertEqual(resume.kind, 'resume-supply')
        change = Confirmation.decode({'action': 'withdraw', 'id': 'x3', 'at': 12})
        self.assertEqual(change.kind, 'stop-sale')
        self.assertEqual(change.stall, 'x3')
        self.assertTrue(change.id.startswith('conf-'))

    def test_carried_record_is_bound_to_target_and_digest_is_stable(self):
        card = make_card('r1', 'New dish', 'new congee', ['congee'], 'New Counter', distance=40)
        decoded = Confirmation.decode({'id': 'c', 'kind': 'resume-supply', 'stall': 'r1',
                                       'at': 5, 'record': card})
        self.assertEqual(decoded.record['id'], 'r1')
        self.assertEqual(decoded.binding, menu_digest(decoded.record))
        # int vs float numeric transport normalises to the same content identity.
        card_float = deepcopy(card)
        card_float['meta']['distance'] = 40.0
        self.assertEqual(menu_digest(card), menu_digest(card_float))

    def test_bad_kind_is_rejected(self):
        with self.assertRaises(InputError):
            Confirmation.decode({'kind': 'teleport', 'stall': 'x', 'at': 1})
        with self.assertRaises(InputError):
            decode_many([{'kind': 'stop-sale'}])


class TestRollbackHttpEntry(unittest.TestCase):
    def setUp(self):
        self.scratch = TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        self.path = Path(self.scratch.name) / 'http.sqlite'
        self.desk = LunchDesk(self.path, lambda: CLOCK)
        self.desk.seed({'effective': SEED_EFFECTIVE, 'initial': {'records': [
            make_card('stall-a', 'Morning congee', 'congee porridge', ['congee', 'porridge'],
                      'East Gate'),
            make_card('stop-stall', 'Stop congee', 'congee porridge', ['congee', 'porridge'],
                      'Old Noodle'),
            make_card('resume-stall', 'Old congee', 'old congee porridge',
                      ['congee', 'porridge'], 'Old Riverside'),
        ], 'config': {}}})
        self.desk.publish({'expected_cursor': 1, 'effective': MISTAKE_EFFECTIVE,
                           'patch': {'records': [make_card('wrong', 'Wrong', 'congee porridge',
                                                          ['congee', 'porridge'], 'Wrong')]}})
        self.accounts = {
            ticket('operator-key-0000000001'): VoucherClerk('operator', operator=True),
            ticket('reader-key-0000000001'): VoucherClerk('reader-1', frozenset(['meal-admin'])),
        }
        self.service = server(self.desk, self.accounts, '127.0.0.1', 0)
        self.worker = Thread(target=self.service.serve_forever,
                             kwargs={'poll_interval': 0.02}, daemon=True)
        self.worker.start()
        self.addCleanup(self.service.server_close)
        self.addCleanup(self.worker.join, 3)
        self.addCleanup(self.service.shutdown)
        self.opener = build_opener(ProxyHandler({}))

    def call(self, method, suffix, body=None, key='operator-key-0000000001'):
        data = None if body is None else json.dumps(body).encode()
        headers = {'Content-Type': 'application/json'}
        if key:
            headers['Authorization'] = 'Bearer ' + key
        request = Request(f'http://127.0.0.1:{self.service.server_port}{suffix}',
                          data=data, headers=headers, method=method)
        try:
            response = self.opener.open(request, timeout=5)
        except HTTPError as exc:
            response = exc
        with response:
            return response.status, json.load(response)

    def test_http_rollback_retry_idempotent_auth_and_lunch_effect(self):
        rollback_body = {
            'expected_cursor': 2, 'effective': ROLLBACK_EFFECTIVE, 'generation': 1,
            'idempotency_key': 'http-rb-001',
            'confirmations': [
                {'id': 'http-stop', 'kind': 'stop-sale', 'stall': 'stop-stall', 'at': 11500},
                {'id': 'http-resume', 'kind': 'resume-supply', 'stall': 'resume-stall',
                 'at': 11800, 'record': resumed_card()},
            ],
        }
        status, first = self.call('POST', '/rollback', rollback_body)
        self.assertEqual(status, 200)
        self.assertEqual(first['cursor'], 3)
        status, retry = self.call('POST', '/rollback', deepcopy(rollback_body))
        self.assertEqual(status, 200)
        self.assertEqual(retry, first)

        status, versions = self.call('GET', '/versions')
        self.assertEqual(status, 200)
        self.assertEqual(len(versions['versions']), 3)

        status, denied = self.call('POST', '/rollback', rollback_body,
                                   key='reader-key-0000000001')
        self.assertEqual(status, 403)
        status, anon = self.call('POST', '/rollback', rollback_body, key=None)
        self.assertEqual(status, 403)

        request = lunch_request()
        status, lunch = self.call('POST', '/lunch', request, key='reader-key-0000000001')
        self.assertEqual(status, 200)
        self.assertEqual(lunch['status'], 'offer-lunch-handoff')
        self.assertEqual({item['id'] for item in lunch['items']},
                         {'stall-a', 'resume-stall'})
        self.assertEqual(lunch['exclusions']['confirmed-stop-sale'], 1)
        self.assertEqual(next(i['counter'] for i in lunch['items'] if i['id'] == 'resume-stall'),
                         'Riverside Resumed Counter')

        status, listing = self.call('GET', '/confirmations')
        self.assertEqual(status, 200)
        self.assertEqual(listing['count'], 2)

        # A confirmation arriving after the rollback changes the next decision;
        # the receipt identity must not reuse the pre-confirmation result.
        status, added = self.call('POST', '/confirmations',
                                   {'confirmations': [{'id': 'http-stop-a', 'kind': 'stop-sale',
                                                        'stall': 'stall-a', 'at': 11900}]})
        self.assertEqual(status, 201)
        self.assertEqual(added['recorded'], 1)
        status, lunch2 = self.call('POST', '/lunch', deepcopy(request),
                                    key='reader-key-0000000001')
        self.assertEqual(status, 200)
        self.assertEqual({item['id'] for item in lunch2['items']}, {'resume-stall'})
        self.assertEqual(lunch2['exclusions']['confirmed-stop-sale'], 2)


if __name__ == '__main__':
    unittest.main()
