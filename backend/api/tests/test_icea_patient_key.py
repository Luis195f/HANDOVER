import base64
import copy
import json
import os
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase

from backend.api.icea_patient_key import (
    PATIENT_DOMAIN,
    backfill_patient_keys,
    build_candidate_scoring_row,
    derive_patient_key,
)
from backend.api.models import IceaBridgeRequest, IceaOutboundEvent, IceaPipelineSnapshot


KEY = base64.urlsafe_b64encode(b'synthetic-icea-key-material-32bytes!').decode('ascii')


def bridge(patient_id='pat-synthetic', suffix='one'):
    return IceaBridgeRequest.objects.create(
        bridge_request_id=f'request-{suffix}:immediate_provisional',
        request_id=f'request-{suffix}-{patient_id}',
        bundle_id=f'bundle-{suffix}-{patient_id}',
        patient_id=patient_id,
        unit_id='icu-a',
        idempotency_key=f'idem-{suffix}',
        payload_hash='a' * 64,
        payload_json={
            'contractVersion': 'handover-icea-context-v1',
            'identity': {
                'patientId': patient_id,
                'requestId': f'request-{suffix}-{patient_id}',
                'bundleId': f'bundle-{suffix}-{patient_id}',
                'episodeId': f'episode-{suffix}-{patient_id}',
            },
            'context': {'grain': 'episode', 'unitId': 'icu-a', 'timestamp': '2026-01-01T12:00:00Z'},
            'provenance': {'lineage': {'patientId': patient_id, 'nested': {'patient_id': patient_id}}},
            'caseMix': {'ageYears': 40},
        },
    )


class IceaPatientKeyTests(TestCase):
    def test_hmac_stable_and_domain_separated(self):
        with patch.dict(os.environ, {'ICEA_PATIENT_KEY_HMAC_KEY': KEY}):
            first = derive_patient_key('pat-synthetic')
            self.assertEqual(first, derive_patient_key('pat-synthetic'))
            self.assertNotEqual(first, derive_patient_key('pat-other'))
            self.assertNotEqual(first, derive_patient_key('pat-synthetic', domain=PATIENT_DOMAIN + b'/other'))
            self.assertTrue(first.startswith('icea1_'))

    def test_missing_or_invalid_key_and_identity_fail_closed(self):
        record = bridge()
        with patch.dict(os.environ, {'ICEA_PATIENT_KEY_HMAC_KEY': ''}):
            with self.assertRaisesRegex(ValueError, 'icea_patient_key_unavailable'):
                build_candidate_scoring_row(record)
            with self.assertRaisesRegex(ValueError, 'icea_patient_key_unavailable'):
                backfill_patient_keys(apply=True)
        with patch.dict(os.environ, {'ICEA_PATIENT_KEY_HMAC_KEY': 'short'}):
            with self.assertRaises(ValueError):
                derive_patient_key('pat-synthetic')
        with patch.dict(os.environ, {'ICEA_PATIENT_KEY_HMAC_KEY': KEY}):
            with self.assertRaisesRegex(ValueError, 'icea_patient_identity_unavailable'):
                derive_patient_key('unknown')
            record.payload_json['identity']['patientId'] = 'pat-other'
            with self.assertRaisesRegex(ValueError, 'icea_patient_identity_unavailable'):
                build_candidate_scoring_row(record)

    def test_candidate_row_excludes_direct_identity_and_does_not_mutate_source(self):
        first = bridge()
        second = bridge(suffix='two')
        other = bridge(patient_id='pat-other', suffix='three')
        source = copy.deepcopy(first.payload_json)
        with patch.dict(os.environ, {'ICEA_PATIENT_KEY_HMAC_KEY': KEY}):
            rows = [build_candidate_scoring_row(record) for record in (first, second, other)]
        self.assertEqual(rows[0]['patient_key'], rows[1]['patient_key'])
        self.assertNotEqual(rows[0]['patient_key'], rows[2]['patient_key'])
        self.assertNotEqual(rows[0]['row_id'], rows[1]['row_id'])
        self.assertNotIn('pat-synthetic', json.dumps(rows[:2]))
        self.assertNotIn('pat-other', json.dumps(rows[2]))
        self.assertNotIn('patientId', json.dumps(rows))
        self.assertNotIn('patient_id', json.dumps(rows))
        first.refresh_from_db()
        self.assertEqual(first.payload_json, source)
        self.assertIsNone(first.patient_key)

    def test_backfill_is_staged_idempotent_and_preserves_legacy_bytes(self):
        event = IceaOutboundEvent.objects.create(
            request_id='outbox-one', idempotency_key='outbox-one', bundle_id='bundle-one',
            patient_id='pat-synthetic', unit_id='icu-a', payload_json={'patientId': 'pat-synthetic'},
        )
        request = bridge()
        snapshot = IceaPipelineSnapshot.objects.create(
            request_id='snapshot-one', bundle_id='bundle-one', patient_id='pat-synthetic', unit_id='icu-a',
        )
        mismatch = IceaOutboundEvent.objects.create(
            request_id='outbox-mismatch', idempotency_key='outbox-mismatch', bundle_id='bundle-two',
            patient_id='pat-synthetic', unit_id='icu-a', payload_json={'patientId': 'pat-other'},
        )
        before = (copy.deepcopy(event.payload_json), copy.deepcopy(request.payload_json), request.payload_hash,
                  request.idempotency_key, event.idempotency_key, event.status, request.status)
        with patch.dict(os.environ, {'ICEA_PATIENT_KEY_HMAC_KEY': KEY}):
            counts = backfill_patient_keys()
            self.assertEqual(counts['IceaOutboundEvent'], (1, 1))
            output = StringIO()
            call_command('backfill_icea_patient_keys', stdout=output)
            self.assertIn('dry-run IceaOutboundEvent: eligible=1 skipped=1', output.getvalue())
            self.assertIsNone(IceaOutboundEvent.objects.get(pk=event.pk).patient_key)
            call_command('backfill_icea_patient_keys', '--apply', stdout=StringIO())
            self.assertEqual(backfill_patient_keys(apply=True)['IceaOutboundEvent'], (0, 1))
        event.refresh_from_db()
        request.refresh_from_db()
        snapshot.refresh_from_db()
        mismatch.refresh_from_db()
        self.assertEqual(event.patient_key, request.patient_key)
        self.assertEqual(event.patient_key, snapshot.patient_key)
        self.assertIsNone(mismatch.patient_key)
        self.assertEqual(before, (event.payload_json, request.payload_json, request.payload_hash,
                                  request.idempotency_key, event.idempotency_key, event.status, request.status))


class IceaPatientKeySchemaMigrationTests(TransactionTestCase):
    def test_old_rows_survive_keyless_schema_migration(self):
        before = ('api', '0021_exception_handover_shift')
        after = ('api', '0022_icea_patient_keys')
        executor = MigrationExecutor(connection)
        executor.migrate([before])
        old_models = executor.loader.project_state([before]).apps
        old_models.get_model('api', 'IceaOutboundEvent').objects.create(
            request_id='old-outbox', idempotency_key='old-outbox', bundle_id='old-bundle',
            patient_id='pat-synthetic', unit_id='icu-a', payload_json={'patientId': 'pat-synthetic'},
        )
        old_models.get_model('api', 'IceaBridgeRequest').objects.create(
            bridge_request_id='old-bridge', request_id='old-bridge', bundle_id='old-bundle',
            patient_id='pat-synthetic', unit_id='icu-a', idempotency_key='old-bridge',
            payload_hash='b' * 64, payload_json={'identity': {'patientId': 'pat-synthetic'}},
        )
        old_models.get_model('api', 'IceaPipelineSnapshot').objects.create(
            request_id='old-snapshot', bundle_id='old-bundle', patient_id='pat-synthetic', unit_id='icu-a',
        )
        MigrationExecutor(connection).migrate([after])
        self.assertIsNone(IceaOutboundEvent.objects.get(request_id='old-outbox').patient_key)
        self.assertIsNone(IceaBridgeRequest.objects.get(request_id='old-bridge').patient_key)
        self.assertIsNone(IceaPipelineSnapshot.objects.get(request_id='old-snapshot').patient_key)
