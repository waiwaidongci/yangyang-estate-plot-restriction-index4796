"""Regression tests for the offline crew batch handoff feature.

The story under test: six routes were checked on a device against map version
4; by the time the crew returns and syncs, the service is on version 5.  Two
routes are covered by new closures, one only carries a source warning, the
other three are unchanged, and one route was uploaded twice.
"""
import copy
import json
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest

from service.application import Application
from service.codec import encode
from service.domain import handoff, workflow
from service.errors import ServiceError
from service.http_api import ApiServer
from service.scenario import load_steps, play
from tests import FIXTURE_DIRECTORY

SCENARIO = FIXTURE_DIRECTORY / 'offline-handoff.json'
BATCH_ID = 'crew-a-return-20261208'


class HandoffTestCase(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / 'handoff.sqlite3'
        self.app = Application(self.path, workflow.configure, workflow.ACTIONS)
        self.steps = load_steps(SCENARIO)
        # Steps 0..10 build releases v1..v5 and the source warning incident.
        for step in self.steps[:11]:
            self.app.dispatch(step.action, step.data)
        self.batch_payload = copy.deepcopy(self.steps[11].data)

    def dispatch(self, action, data):
        return self.app.dispatch(action, data)[0]

    def submit_canonical(self):
        return self.dispatch('submit-offline-batch', copy.deepcopy(self.batch_payload))

    def read_batch(self, batch_id=BATCH_ID):
        return self.dispatch('read-handoff', {'batch': batch_id})

    def item(self, manifest, key):
        return next(item for item in manifest['items'] if item['item_key'] == key)


class OfflineHandoffScenarioTests(HandoffTestCase):
    def test_documented_fixture_plays_every_step(self):
        # The shared setUp already applied the setup steps; play the whole
        # documented fixture against a fresh database.
        fresh = Application(Path(self.directory.name) / 'full-scenario.sqlite3',
                           workflow.configure, workflow.ACTIONS)
        report = play(fresh, self.steps)
        self.assertEqual(report['passed'], len(self.steps))
        self.assertEqual(len(self.steps), 28)

    def test_six_routes_form_release_and_recheck_lists_with_original_versions(self):
        manifest = self.submit_canonical()

        self.assertTrue(manifest['created'])
        self.assertEqual(manifest['status'], 'awaiting_recheck')
        self.assertEqual(manifest['synced_version'], 5)
        self.assertEqual(manifest['incident_sequence'], 1)
        self.assertEqual(manifest['release_keys'], ['route-01', 'route-02', 'route-03'])
        self.assertEqual(manifest['recheck_keys'], ['route-04', 'route-05', 'route-06'])
        self.assertEqual(manifest['blocked_keys'], [])
        self.assertEqual(manifest['counts'], {
            'entries': 7, 'items': 6, 'duplicates': 1,
            'released_at_handoff': 3, 'pending_recheck': 3,
            'recheck_cleared': 0, 'recheck_blocked': 0, 'release_total': 3,
        })

        # The duplicated upload is recorded once as a collapsed duplicate.
        self.assertEqual(len(manifest['duplicates']), 1)
        duplicate = manifest['duplicates'][0]
        self.assertEqual(duplicate['ordinal'], 7)
        self.assertEqual(duplicate['item_key'], 'route-03')
        self.assertEqual(duplicate['reason'], 'duplicate_item')
        self.assertEqual({item['item_key'] for item in manifest['items']},
                         {f'route-0{i}' for i in range(1, 7)})

        # Original device version and conclusion survive on every item.
        for key in (f'route-0{i}' for i in range(1, 7)):
            item = self.item(manifest, key)
            self.assertEqual(item['version'], 4)
            self.assertEqual(item['device_version'], 4)
            self.assertEqual(item['original_version'], 4)
            self.assertEqual(item['outcome'], 'field_route_clear')
            self.assertEqual(item['device_outcome'], 'field_route_clear')
            self.assertEqual(item['original_outcome'], 'field_route_clear')
            self.assertEqual(item['device']['version'], 4)
            self.assertEqual(item['device']['outcome'], 'field_route_clear')
            self.assertEqual(item['current_version'], 5)
            self.assertEqual(item['query']['plot'], 'cedar-six')

        # The three unchanged routes are released with the unchanged_clear reason.
        for key in ('route-01', 'route-02', 'route-03'):
            item = self.item(manifest, key)
            self.assertEqual(item['disposition'], 'released')
            self.assertEqual(item['recheck_state'], 'not_required')
            self.assertEqual(item['state'], 'released')
            self.assertEqual(item['reason'], 'unchanged_clear')
            self.assertEqual(item['current_outcome'], 'field_route_clear')

        # The two routes pressed by the new v5 closures cannot be handoff complete.
        for key, closure in (('route-04', 'closure-r4'), ('route-05', 'closure-r5')):
            item = self.item(manifest, key)
            self.assertEqual(item['disposition'], 'pending_recheck')
            self.assertEqual(item['recheck_state'], 'pending')
            self.assertEqual(item['state'], 'pending_recheck')
            self.assertEqual(item['reason'], 'new_closure')
            self.assertIn(closure, item['reason_detail'])
            self.assertEqual(item['current_outcome'], 'route_intersects_work_bounds')
            self.assertIn(closure, item['current']['match_ids'])
            # The original clear conclusion is still the device record.
            self.assertEqual(item['device']['outcome'], 'field_route_clear')

        # The sixth route has only the source warning left.
        warned = self.item(manifest, 'route-06')
        self.assertEqual(warned['reason'], 'source_warning')
        self.assertEqual(warned['current_outcome'], 'survey_review_required')
        self.assertIn('source-warning-r6', warned['reason_detail'])
        self.assertTrue(any(
            note['incident'] == 'source-warning-r6'
            for match in warned['current']['matches'] for note in match['warnings']))

        # The whole manifest is JSON-serializable through the service codec.
        encode(manifest)

    def test_manifest_is_readable_back_after_reopen(self):
        self.submit_canonical()
        reopened = Application(self.path, workflow.configure, workflow.ACTIONS)
        manifest = reopened.dispatch('read-offline-handoff', {'batch_id': BATCH_ID})[0]
        self.assertEqual(manifest['release_keys'], ['route-01', 'route-02', 'route-03'])
        self.assertEqual(manifest['recheck_keys'], ['route-04', 'route-05', 'route-06'])
        self.assertEqual(self.item(manifest, 'route-04')['device_version'], 4)
        self.assertEqual(self.item(manifest, 'route-04')['device_outcome'], 'field_route_clear')
        queue = reopened.dispatch('handoff-recheck-queue', {})[0]
        self.assertEqual([row['item_key'] for row in queue['pending']],
                         ['route-04', 'route-05', 'route-06'])

    def test_same_batch_retry_never_duplicates_and_reused_id_conflicts(self):
        first = self.submit_canonical()
        second = self.submit_canonical()
        self.assertTrue(first['created'])
        self.assertFalse(second['created'])
        self.assertEqual(second['counts'], first['counts'])
        self.assertEqual(second['release_keys'], first['release_keys'])
        self.assertEqual(second['recheck_keys'], first['recheck_keys'])

        with self.app.storage.connection() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM handoff_batch').fetchone()[0], 1)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM handoff_item').fetchone()[0], 6)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM handoff_duplicate').fetchone()[0], 1)

        changed = copy.deepcopy(self.batch_payload)
        changed['crew'] = 'another-crew'
        with self.assertRaises(ServiceError) as caught:
            self.dispatch('submit-handoff-batch', changed)
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(caught.exception.code, 'batch_reused')

        # A retry through a different action alias hits the same idempotent path.
        via_alias = self.dispatch('handoff-manifest', {'batch': BATCH_ID})
        self.assertEqual(via_alias['counts']['items'], 6)

    def test_duplicate_route_with_other_item_key_is_collapsed(self):
        payload = {
            'batch': 'batch-cross-key-dup',
            'crew': 'crew-b',
            'items': [
                {'item': 'check-a', 'version': 4, 'outcome': 'field_route_clear',
                 'query': {'plot': 'cedar-six', 'route': [[5, 10], [55, 10]]}},
                {'item': 'check-b', 'version': 4, 'outcome': 'field_route_clear',
                 'query': {'plot': 'cedar-six', 'route': [[5, 10], [55, 10]]}},
            ],
        }
        manifest = self.dispatch('submit-offline-batch', payload)
        self.assertEqual(manifest['counts']['items'], 1)
        self.assertEqual(manifest['counts']['duplicates'], 1)
        self.assertEqual(manifest['duplicates'][0]['reason'], 'duplicate_route')
        self.assertEqual(manifest['release_keys'], ['check-a'])

        conflicting = {
            'batch': 'batch-key-conflict',
            'items': [
                {'item': 'same-key', 'version': 4, 'outcome': 'field_route_clear',
                 'query': {'plot': 'cedar-six', 'route': [[5, 10], [55, 10]]}},
                {'item': 'same-key', 'version': 4, 'outcome': 'field_route_clear',
                 'query': {'plot': 'cedar-six', 'route': [[100, 10], [100, 50]]}},
            ],
        }
        with self.assertRaises(ServiceError) as caught:
            self.dispatch('submit-offline-batch', conflicting)
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(caught.exception.code, 'batch_item_conflict')
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute(
                'SELECT COUNT(*) FROM handoff_batch WHERE batch_id=?',
                ('batch-key-conflict',)).fetchone()[0], 0)

    def test_recheck_completion_is_terminal_and_sticky(self):
        self.submit_canonical()
        # The source warning is resolved through the existing incident flow first.
        self.dispatch('clear-evidence', {
            'incident': 'source-warning-r6', 'cause': 'Source team corrected wording',
            'expected_incident_sequence': 1})

        done_r6 = self.dispatch('complete-handoff-recheck', {
            'batch': BATCH_ID, 'item': 'route-06', 'operator': 'recheck-lead',
            'note': 'Warning resolved and route re-walked', 'verdict': 'confirmed',
            'expected_version': 5, 'expected_incident_sequence': 2})
        self.assertEqual(done_r6['verdict'], 'cleared')
        self.assertEqual(done_r6['recheck_state'], 'completed')
        self.assertEqual(done_r6['state'], 'recheck_cleared')
        self.assertEqual(done_r6['pending_keys'], ['route-04', 'route-05'])
        self.assertEqual(done_r6['release_keys'], ['route-01', 'route-02', 'route-03', 'route-06'])

        done_r4 = self.dispatch('complete-recheck', {
            'batch': BATCH_ID, 'item': 'route-04', 'operator': 'recheck-lead',
            'note': 'Closure fence confirmed', 'verdict': 'blocked'})
        self.assertEqual(done_r4['state'], 'recheck_blocked')
        self.assertEqual(done_r4['pending_keys'], ['route-05'])
        self.assertEqual(done_r4['blocked_keys'], ['route-04'])

        # Identical retry of the same completion is idempotent and writes no event.
        replay = self.dispatch('complete-handoff-recheck', {
            'batch': BATCH_ID, 'item': 'route-06', 'operator': 'recheck-lead',
            'note': 'Warning resolved and route re-walked', 'verdict': 'confirmed',
            'expected_version': 5, 'expected_incident_sequence': 2})
        self.assertTrue(replay['replayed'])
        self.assertEqual(replay['ordinal'], 1)

        # A different completion for an already completed item is rejected; the
        # item can never be pushed back to the pending list.
        with self.assertRaises(ServiceError) as caught:
            self.dispatch('complete-handoff-recheck', {
                'batch': BATCH_ID, 'item': 'route-06', 'operator': 'other-lead',
                'note': 'A conflicting second verdict', 'verdict': 'blocked'})
        self.assertEqual(caught.exception.code, 'recheck_already_completed')

        done_r5 = self.dispatch('recheck-handoff-item', {
            'batch_id': BATCH_ID, 'item_key': 'route-05', 'operator': 'recheck-lead',
            'note': 'Closure fence confirmed', 'verdict': 'closed'})
        self.assertEqual(done_r5['batch_status'], 'complete')
        self.assertEqual(done_r5['pending_keys'], [])
        self.assertEqual(done_r5['blocked_keys'], ['route-04', 'route-05'])

        with self.app.storage.connection() as db:
            self.assertEqual(db.execute(
                'SELECT COUNT(*) FROM handoff_recheck_event').fetchone()[0], 3)
            pending = db.execute(
                "SELECT COUNT(*) FROM handoff_item WHERE recheck_state='pending'").fetchone()[0]
            self.assertEqual(pending, 0)

        # Re-uploading the original batch after all rechecks must return the
        # settled manifest instead of re-classifying or resetting anything.
        resubmit = self.submit_canonical()
        self.assertFalse(resubmit['created'])
        self.assertEqual(resubmit['status'], 'complete')
        self.assertEqual(resubmit['recheck_keys'], [])
        self.assertEqual(resubmit['release_keys'], ['route-01', 'route-02', 'route-03', 'route-06'])
        self.assertEqual(resubmit['blocked_keys'], ['route-04', 'route-05'])
        self.assertEqual(self.item(resubmit, 'route-06')['recheck']['verdict'], 'cleared')
        self.assertEqual(self.item(resubmit, 'route-04')['recheck']['verdict'], 'blocked')
        # Original device record is still untouched.
        self.assertEqual(self.item(resubmit, 'route-04')['device_version'], 4)
        self.assertEqual(self.item(resubmit, 'route-04')['device_outcome'], 'field_route_clear')

        # State survives a process/restart-style reopen.
        reopened = Application(self.path, workflow.configure, workflow.ACTIONS)
        persisted = reopened.dispatch('read-handoff', {'batch': BATCH_ID})[0]
        self.assertEqual(persisted['status'], 'complete')
        self.assertEqual(persisted['recheck_keys'], [])
        self.assertEqual(persisted['release_keys'], ['route-01', 'route-02', 'route-03', 'route-06'])
        self.assertEqual(persisted['blocked_keys'], ['route-04', 'route-05'])
        self.assertEqual(reopened.dispatch('handoff-recheck-queue', {})[0]['pending'], [])

    def test_completion_validation_and_optimistic_evidence(self):
        self.submit_canonical()

        # Auto-released items are not on the recheck list.
        with self.assertRaises(ServiceError) as caught:
            self.dispatch('complete-handoff-recheck', {
                'batch': BATCH_ID, 'item': 'route-01', 'operator': 'recheck-lead',
                'note': 'Already released', 'verdict': 'cleared'})
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(caught.exception.code, 'recheck_not_open')

        # Unknown batch and item.
        with self.assertRaises(ServiceError) as caught:
            self.dispatch('complete-handoff-recheck', {
                'batch': 'missing', 'item': 'route-04', 'operator': 'lead',
                'note': 'x', 'verdict': 'cleared'})
        self.assertEqual(caught.exception.status, 404)
        with self.assertRaises(ServiceError) as caught:
            self.dispatch('complete-handoff-recheck', {
                'batch': BATCH_ID, 'item': 'route-99', 'operator': 'lead',
                'note': 'x', 'verdict': 'cleared'})
        self.assertEqual(caught.exception.code, 'handoff_item_unknown')

        # Bad verdict and bad operator are 422 input errors.
        with self.assertRaises(ServiceError) as caught:
            self.dispatch('complete-handoff-recheck', {
                'batch': BATCH_ID, 'item': 'route-04', 'operator': 'recheck-lead',
                'note': 'x', 'verdict': 'maybe'})
        self.assertEqual(caught.exception.status, 422)
        with self.assertRaises(ServiceError) as caught:
            self.dispatch('complete-handoff-recheck', {
                'batch': BATCH_ID, 'item': 'route-04', 'operator': 'Bad Operator',
                'note': 'x', 'verdict': 'cleared'})
        self.assertEqual(caught.exception.status, 422)

        # Optimistic concurrency against the current release/incident head.
        with self.assertRaises(ServiceError) as caught:
            self.dispatch('complete-handoff-recheck', {
                'batch': BATCH_ID, 'item': 'route-04', 'operator': 'recheck-lead',
                'note': 'x', 'verdict': 'cleared', 'expected_version': 4})
        self.assertEqual(caught.exception.code, 'stale_handoff_evidence')
        with self.assertRaises(ServiceError) as caught:
            self.dispatch('complete-handoff-recheck', {
                'batch': BATCH_ID, 'item': 'route-04', 'operator': 'recheck-lead',
                'note': 'x', 'verdict': 'cleared', 'expected_incident_sequence': 0})
        self.assertEqual(caught.exception.code, 'stale_handoff_evidence')

        # The failed attempts did not complete the item.
        manifest = self.read_batch()
        self.assertEqual(self.item(manifest, 'route-04')['recheck_state'], 'pending')
        self.assertEqual(manifest['recheck_keys'], ['route-04', 'route-05', 'route-06'])

    def test_submit_validates_payload_and_unknown_device_version(self):
        with self.assertRaises(ServiceError) as caught:
            self.dispatch('submit-offline-batch', {'crew': 'no-batch', 'items': []})
        self.assertEqual(caught.exception.status, 422)

        bad_item = {'batch': 'batch-bad-item', 'items': [
            {'item': 'route-01', 'version': 4,
             'query': {'plot': 'cedar-six', 'route': [[5, 10], [55, 10]]}}]}
        with self.assertRaises(ServiceError) as caught:
            self.dispatch('submit-offline-batch', bad_item)
        self.assertEqual(caught.exception.status, 422)

        unknown_version = {'batch': 'batch-unknown-version', 'items': [
            {'item': 'route-01', 'version': 99, 'outcome': 'field_route_clear',
             'query': {'plot': 'cedar-six', 'route': [[5, 10], [55, 10]]}}]}
        with self.assertRaises(ServiceError) as caught:
            self.dispatch('submit-offline-batch', unknown_version)
        self.assertEqual(caught.exception.status, 404)
        self.assertEqual(caught.exception.code, 'version_unknown')
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute(
                'SELECT COUNT(*) FROM handoff_batch WHERE batch_id=?',
                ('batch-unknown-version',)).fetchone()[0], 0)

    def test_device_snapshot_signature_and_query_are_immutably_stored(self):
        device_result = {'outcome': 'field_route_clear', 'version': 4, 'match_ids': ['band-r1']}
        payload = {'batch': 'batch-snapshot', 'crew': 'crew-c', 'device': 'tab-9', 'items': [
            {'item': 'route-01', 'version': 4, 'outcome': 'field_route_clear',
             'signature': 'device-signature-abc', 'result': device_result,
             'query': {'plot': 'cedar-six', 'route': [[5, 10], [55, 10]]}}]}
        manifest = self.dispatch('submit-offline-batch', payload)
        item = self.item(manifest, 'route-01')
        self.assertEqual(item['device']['result'], device_result)
        self.assertEqual(item['device']['signature'], 'device-signature-abc')
        with self.app.storage.connection() as db:
            row = db.execute(
                'SELECT device_snapshot,device_signature,query FROM handoff_item '
                'WHERE batch_id=? AND item_key=?', ('batch-snapshot', 'route-01')).fetchone()
        self.assertEqual(json.loads(row['device_snapshot']), device_result)
        self.assertEqual(row['device_signature'], 'device-signature-abc')
        self.assertEqual(json.loads(row['query'])['route'], [[5, 10], [55, 10]])

    def test_batch_index_and_queue_listing(self):
        self.submit_canonical()
        listing = self.dispatch('list-handoffs', {'limit': 10})
        self.assertIsNone(listing['next_before'])
        self.assertEqual(len(listing['batches']), 1)
        summary = listing['batches'][0]
        self.assertEqual(summary['batch_id'], BATCH_ID)
        self.assertEqual(summary['item_count'], 6)
        self.assertEqual(summary['duplicate_count'], 1)
        self.assertEqual(summary['pending_count'], 3)
        self.assertEqual(summary['completed_count'], 0)

        queue = self.dispatch('offline-handoff-queue', {'limit': 10})
        self.assertEqual([row['item_key'] for row in queue['pending']],
                         ['route-04', 'route-05', 'route-06'])

    def test_device_result_shape_routes_alias_and_derived_keys(self):
        # Items may be raw device saved results: conclusion/version nested in
        # ``result``, the list may be called ``routes`` and ids may be absent.
        payload = {'batch': 'batch-device-shapes', 'routes': [
            {'route_id': 'device-r4',
             'result': {'version': 4, 'outcome': 'field_route_clear', 'match_ids': []},
             'query': {'plot': 'cedar-six', 'route': [[10, 50], [50, 50]]}},
            {'query': {'plot': 'cedar-six', 'route': [[5, 10], [55, 10]]},
             'version': 4, 'outcome': 'field_route_clear'},
        ]}
        manifest = self.dispatch('sync-offline-batch', payload)
        keys = sorted(manifest['release_keys'] + manifest['recheck_keys'])
        self.assertEqual(len(keys), 2)
        r4 = self.item(manifest, 'device-r4')
        self.assertEqual(r4['device_version'], 4)
        self.assertEqual(r4['device_outcome'], 'field_route_clear')
        self.assertEqual(r4['current_outcome'], 'route_intersects_work_bounds')
        self.assertEqual(r4['reason'], 'new_closure')
        # The keyless clear route gets a stable route-derived item key and is released.
        derived = [key for key in manifest['release_keys'] if key.startswith('route-')]
        self.assertEqual(len(derived), 1)
        keyless = self.item(manifest, derived[0])
        self.assertEqual(keyless['status'], 'released')
        # List noun aliases carry the same entries after the JSON round trip.
        self.assertEqual(manifest['released'], manifest['release_list'])
        self.assertEqual(manifest['pending'], manifest['recheck_list'])


class HandoffHttpTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / 'handoff-http.sqlite3'
        self.app = Application(self.path, workflow.configure, workflow.ACTIONS)
        steps = load_steps(SCENARIO)
        for step in steps[:11]:
            self.app.dispatch(step.action, step.data)
        self.batch_payload = copy.deepcopy(steps[11].data)
        self.server = ApiServer(('127.0.0.1', 0), self.app)
        self.addCleanup(self.server.server_close)
        self.worker = Thread(target=self.server.serve_forever, kwargs={'poll_interval': 0.02}, daemon=True)
        self.worker.start()
        self.addCleanup(self.worker.join, 2)
        self.addCleanup(self.server.shutdown)

    def request(self, method, path, body=None):
        conn = HTTPConnection(*self.server.server_address, timeout=5)
        self.addCleanup(conn.close)
        raw = json.dumps(body).encode('utf-8') if body is not None else b''
        headers = {'Content-Type': 'application/json'} if body is not None else {}
        conn.request(method, path, raw, headers)
        response = conn.getresponse()
        return response.status, json.loads(response.read())

    def test_actions_discovered_and_batch_flow_over_http(self):
        status, body = self.request('GET', '/v1/actions')
        self.assertEqual(status, 200)
        self.assertIn('submit-offline-batch', body['actions'])
        self.assertIn('complete-handoff-recheck', body['actions'])

        status, body = self.request('POST', '/v1/actions/submit-offline-batch', self.batch_payload)
        self.assertEqual(status, 200)
        self.assertFalse(body['replayed'])
        manifest = body['result']
        self.assertEqual(manifest['release_keys'], ['route-01', 'route-02', 'route-03'])
        self.assertEqual(manifest['recheck_keys'], ['route-04', 'route-05', 'route-06'])
        self.assertEqual(manifest['counts']['duplicates'], 1)
        self.assertEqual(manifest['items'][3]['device_version'], 4)

        # Retry the same batch over HTTP: domain idempotency, no duplicates.
        status, retry = self.request('POST', '/v1/actions/submit-offline-batch', self.batch_payload)
        self.assertEqual(status, 200)
        self.assertTrue(retry['result']['created'] is False)
        self.assertEqual(retry['result']['counts']['items'], 6)

        status, readback = self.request('POST', '/v1/actions/read-handoff', {'batch': BATCH_ID})
        self.assertEqual(status, 200)
        self.assertEqual(readback['result']['recheck_keys'], ['route-04', 'route-05', 'route-06'])

        status, completed = self.request('POST', '/v1/actions/complete-handoff-recheck', {
            'batch': BATCH_ID, 'item': 'route-04', 'operator': 'recheck-lead',
            'note': 'Closure confirmed', 'verdict': 'blocked'})
        self.assertEqual(status, 200)
        self.assertEqual(completed['result']['state'], 'recheck_blocked')


class HandoffModuleAliasTests(unittest.TestCase):
    def test_batch_alias_module_reexports_canonical_implementation(self):
        from service.domain import batch as batch_alias
        self.assertIs(batch_alias.submit, handoff.submit)
        self.assertIs(batch_alias.complete_recheck, handoff.complete)
        self.assertIs(batch_alias.read_manifest, handoff.read)
        self.assertTrue(callable(handoff.submit_batch))
        self.assertTrue(callable(handoff.complete_recheck))


if __name__ == '__main__':
    unittest.main()
