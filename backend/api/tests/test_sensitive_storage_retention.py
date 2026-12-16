import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from unittest.mock import Mock, patch

from django.core.management import call_command
from django.test import RequestFactory, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from backend.api.clinical_storage import ENCRYPTED_BUNDLE_MARKER, decrypt_bundle_document, encrypt_bundle_document
from backend.api.icea_payload_mapper import build_icea_bridge_payload
from backend.api.icea import enqueue_icea_outbound_event_for_transaction
from backend.api.icea_bridge_service import _upsert_bridge_request, enqueue_icea_bridge_request_for_bundle_record
from backend.api.icea_pipeline import (
    IceaPipelineConfigurationError, ensure_pipeline_snapshot_from_bundle,
    record_pipeline_activity, record_status_refresh,
)
from backend.api.models import (
    HandoverBundleRecord,
    IceaBridgeRequest,
    IceaOutboundEvent,
    IceaPipelineEvent,
    IceaPipelineSnapshot,
)
from backend.api.tests.icea_test_utils import authenticate_api_client, build_fhir_response, build_icea_bundle


class SensitiveBundleStorageTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        authenticate_api_client(self.client, sub='auth0|storage-nurse', unit_ids=['icu-a'])
        self.tx_url = reverse('fhir-transaction')
        self.read_url = reverse('handover-etl-read', kwargs={'bundle_id': 'bundle-sensitive-001'})
        self.bundle = {
            'resourceType': 'Bundle',
            'id': 'bundle-sensitive-001',
            'type': 'transaction',
            'signature': [
                {
                    'type': [{'code': 'signature'}],
                    'when': '2026-03-10T11:00:00Z',
                    'onBehalfOf': {
                        'reference': 'Organization/icu-a',
                        'identifier': {'system': 'urn:handover:unit-id', 'value': 'icu-a'},
                        'display': 'icu-a',
                    },
                }
            ],
            'entry': [
                {
                    'request': {'method': 'POST', 'url': 'Patient'},
                    'resource': {
                        'resourceType': 'Patient',
                        'id': 'patient-sensitive-001',
                        'name': [{'family': 'Sensitive', 'given': ['Paciente']}],
                    },
                }
            ],
        }

    def _auth_etl(self):
        claims = {
            'sub': 'auth0|svc-etl',
            'roles': ['service_etl'],
            'permissions': ['handover:etl:read'],
            'scope': 'handover:etl:read',
            'gty': 'client-credentials',
        }
        user = type('User', (), {'is_authenticated': True, 'claims': claims, 'sub': 'auth0|svc-etl', 'username': 'svc'})()
        self.client.force_authenticate(user=user, token=claims)
        self.client.credentials(HTTP_AUTHORIZATION='Bearer etl-token', HTTP_X_UNIT_ID='icu-a')

    @patch('backend.api.views._post_transaction_to_fhir')
    def test_transaction_persists_encrypted_bundle_and_etl_reads_decrypted_payload(self, mock_post):
        mock_post.return_value = build_fhir_response()

        response = self.client.post(
            self.tx_url,
            data=self.bundle,
            format='json',
            HTTP_X_REQUEST_ID='req-sensitive-001',
        )

        self.assertEqual(response.status_code, 201)
        record = HandoverBundleRecord.objects.get(request_id='req-sensitive-001')
        self.assertEqual(record.bundle_json.get('_storage'), ENCRYPTED_BUNDLE_MARKER)
        self.assertEqual(record.encryption_metadata.get('at_rest'), 'application-aes-256-gcm')
        persisted_text = json.dumps(record.bundle_json, ensure_ascii=False)
        self.assertNotIn('Paciente', persisted_text)
        self.assertNotIn('patient-sensitive-001', persisted_text)

        self._auth_etl()
        read_response = self.client.get(self.read_url)

        self.assertEqual(read_response.status_code, 200)
        self.assertEqual(json.loads(read_response.content), decrypt_bundle_document(record.bundle_json))
        self.assertEqual(read_response['Cache-Control'], 'private, no-store')
        self.assertIn('Authorization', [value.strip() for value in read_response['Vary'].split(',')])


    @override_settings(SECRET_KEY='legacy-secret-key', HANDOVER_BUNDLE_ENCRYPTION_KEY='')
    def test_legacy_secret_key_bundle_remains_readable_after_env_key_is_enabled(self):
        encrypted_bundle, metadata = encrypt_bundle_document(self.bundle)

        self.assertEqual(metadata['key_source'], 'secret_key_derived')

        with override_settings(SECRET_KEY='legacy-secret-key', HANDOVER_BUNDLE_ENCRYPTION_KEY='env-bundle-key'):
            self.assertEqual(
                decrypt_bundle_document(encrypted_bundle, encryption_metadata=metadata),
                self.bundle,
            )

    @override_settings(SECRET_KEY='legacy-secret-key', HANDOVER_BUNDLE_ENCRYPTION_KEY='env-bundle-key')
    def test_env_key_bundle_round_trips_with_metadata(self):
        encrypted_bundle, metadata = encrypt_bundle_document(self.bundle)

        self.assertEqual(metadata['key_source'], 'env')
        self.assertEqual(
            decrypt_bundle_document(encrypted_bundle, encryption_metadata=metadata),
            self.bundle,
        )

    def test_expired_bundle_is_hidden_before_etl_read(self):
        encrypted_bundle, metadata = encrypt_bundle_document(self.bundle)
        record = HandoverBundleRecord.objects.create(
            bundle_id='bundle-sensitive-001',
            patient_id='patient-sensitive-001',
            unit_id='icu-a',
            request_id='req-sensitive-expired',
            bundle_json=encrypted_bundle,
            encryption_metadata=metadata,
            expires_at=timezone.now() - timedelta(minutes=1),
        )

        self._auth_etl()
        response = self.client.get(self.read_url)

        self.assertEqual(response.status_code, 404)
        self.assertTrue(HandoverBundleRecord.objects.filter(id=record.id).exists())


class SensitiveRetentionPruningTests(TestCase):
    def test_prune_sensitive_records_removes_expired_icea_artifacts_without_reclassifying_them(self):
        old = timezone.now() - timedelta(days=3)
        encrypted_bundle, metadata = encrypt_bundle_document(build_icea_bundle(bundle_id='bundle-prune-001'))
        record = HandoverBundleRecord.objects.create(
            bundle_id='bundle-prune-001',
            patient_id='pat-prune-001',
            unit_id='icu-a',
            request_id='req-prune-001',
            bundle_json=encrypted_bundle,
            encryption_metadata=metadata,
            expires_at=timezone.now() - timedelta(minutes=1),
        )
        delivered = IceaOutboundEvent.objects.create(
            request_id='req-outbox-delivered',
            idempotency_key='req-outbox-delivered',
            bundle_id='bundle-prune-001',
            patient_id='pat-prune-001',
            unit_id='icu-a',
            payload_json={'bundleId': 'bundle-prune-001'},
            status=IceaOutboundEvent.STATUS_DELIVERED,
        )
        retry = IceaOutboundEvent.objects.create(
            request_id='req-outbox-retry',
            idempotency_key='req-outbox-retry',
            bundle_id='bundle-prune-002',
            patient_id='pat-prune-002',
            unit_id='icu-a',
            payload_json={'bundleId': 'bundle-prune-002'},
            status=IceaOutboundEvent.STATUS_RETRY,
        )
        queued = IceaOutboundEvent.objects.create(
            request_id='req-outbox-queued', idempotency_key='req-outbox-queued',
            bundle_id='bundle-prune-005', patient_id='pat-prune-005', unit_id='icu-a',
            payload_json={'bundleId': 'bundle-prune-005'}, status=IceaOutboundEvent.STATUS_QUEUED,
        )
        scored = IceaBridgeRequest.objects.create(
            bridge_request_id='req-bridge-prune:immediate_provisional',
            request_id='req-bridge-prune',
            bundle_id='bundle-prune-001',
            patient_id='pat-prune-001',
            unit_id='icu-a',
            scoring_mode=IceaBridgeRequest.SCORING_MODE_IMMEDIATE,
            idempotency_key='req-bridge-prune:immediate_provisional:abcd',
            payload_hash='abcd' * 16,
            payload_json={'contractVersion': 'handover-icea-bridge-v1'},
            status=IceaBridgeRequest.STATUS_SCORED,
        )
        pending = IceaBridgeRequest.objects.create(
            bridge_request_id='req-bridge-pending:immediate_provisional',
            request_id='req-bridge-pending',
            bundle_id='bundle-prune-003',
            patient_id='pat-prune-003',
            unit_id='icu-a',
            scoring_mode=IceaBridgeRequest.SCORING_MODE_IMMEDIATE,
            idempotency_key='req-bridge-pending:immediate_provisional:efgh',
            payload_hash='efgh' * 16,
            payload_json={'contractVersion': 'handover-icea-bridge-v1'},
            status=IceaBridgeRequest.STATUS_PENDING,
        )
        queued_bridge = IceaBridgeRequest.objects.create(
            bridge_request_id='req-bridge-queued:immediate_provisional',
            request_id='req-bridge-queued', bundle_id='bundle-prune-006',
            patient_id='pat-prune-006', unit_id='icu-a',
            scoring_mode=IceaBridgeRequest.SCORING_MODE_IMMEDIATE,
            idempotency_key='req-bridge-queued:immediate_provisional:ijkl',
            payload_hash='ijkl' * 16, payload_json={'contractVersion': 'handover-icea-bridge-v1'},
            status=IceaBridgeRequest.STATUS_QUEUED,
        )
        snapshot = IceaPipelineSnapshot.objects.create(
            request_id='req-snapshot-prune',
            bundle_id='bundle-prune-001',
            patient_id='pat-prune-001',
            unit_id='icu-a',
            visible_status=IceaPipelineSnapshot.STATUS_SUCCEEDED,
            last_stage='normalize',
            stage_statuses={'normalize': {'status': 'succeeded'}},
        )
        running_snapshot = IceaPipelineSnapshot.objects.create(
            request_id='req-snapshot-running',
            bundle_id='bundle-prune-004',
            patient_id='pat-prune-004',
            unit_id='icu-a',
            visible_status=IceaPipelineSnapshot.STATUS_RUNNING,
            last_stage='normalize',
            stage_statuses={'normalize': {'status': 'running'}},
        )
        event = IceaPipelineEvent.objects.create(
            request_id='req-event-prune',
            bundle_id='bundle-prune-001',
            patient_id='pat-prune-001',
            unit_id='icu-a',
            stage='normalize',
            status='succeeded',
            source='manual-action',
        )
        current = IceaOutboundEvent.objects.create(
            request_id='pat-synthetic-current', idempotency_key='pat-synthetic-current',
            bundle_id='bundle-current', patient_id='pat-synthetic', unit_id='icu-a',
            payload_json={'patientId': 'pat-synthetic'}, status=IceaOutboundEvent.STATUS_QUEUED,
        )
        current_bridge = IceaBridgeRequest.objects.create(
            bridge_request_id='pat-synthetic-current:immediate_provisional',
            request_id='pat-synthetic-current', bundle_id='bundle-current',
            patient_id='pat-synthetic', unit_id='icu-a',
            scoring_mode=IceaBridgeRequest.SCORING_MODE_IMMEDIATE,
            idempotency_key='pat-synthetic-current:immediate_provisional:current',
            payload_hash='current' * 8, payload_json={'patientId': 'pat-synthetic'},
            status=IceaBridgeRequest.STATUS_QUEUED,
        )
        current_snapshot = IceaPipelineSnapshot.objects.create(
            request_id='pat-synthetic-current', bundle_id='bundle-current',
            patient_id='pat-synthetic', unit_id='icu-a',
            visible_status=IceaPipelineSnapshot.STATUS_RUNNING,
        )
        current_event = IceaPipelineEvent.objects.create(
            request_id='pat-synthetic-current', bundle_id='bundle-current',
            patient_id='pat-synthetic', unit_id='icu-a', stage='score',
            status='running', source='manual-action',
        )

        IceaOutboundEvent.objects.filter(id=delivered.id).update(created_at=old)
        IceaOutboundEvent.objects.filter(id=retry.id).update(created_at=old)
        IceaOutboundEvent.objects.filter(id=queued.id).update(created_at=old)
        IceaBridgeRequest.objects.filter(id=scored.id).update(updated_at=old)
        IceaBridgeRequest.objects.filter(id=pending.id).update(updated_at=old)
        IceaBridgeRequest.objects.filter(id=queued_bridge.id).update(updated_at=old)
        IceaPipelineSnapshot.objects.filter(id=snapshot.id).update(updated_at=old)
        IceaPipelineSnapshot.objects.filter(id=running_snapshot.id).update(updated_at=old)
        IceaPipelineEvent.objects.filter(id=event.id).update(created_at=old)

        call_command('prune_sensitive_records', bundle_days=1, technical_days=1)

        self.assertFalse(HandoverBundleRecord.objects.filter(request_id='req-prune-001').exists())
        tombstone = HandoverBundleRecord.objects.get(id=record.pk)
        self.assertIsNone(tombstone.bundle_json)
        self.assertIsNone(tombstone.response_json)
        self.assertEqual(tombstone.patient_id, '')
        self.assertEqual(tombstone.unit_id, '')
        self.assertFalse(IceaOutboundEvent.objects.filter(id=delivered.id).exists())
        self.assertFalse(IceaOutboundEvent.objects.filter(id=retry.id).exists())
        self.assertFalse(IceaOutboundEvent.objects.filter(id=queued.id).exists())
        self.assertFalse(IceaBridgeRequest.objects.filter(id=scored.id).exists())
        self.assertFalse(IceaBridgeRequest.objects.filter(id=pending.id).exists())
        self.assertFalse(IceaBridgeRequest.objects.filter(id=queued_bridge.id).exists())
        self.assertFalse(IceaPipelineSnapshot.objects.filter(id=snapshot.id).exists())
        self.assertFalse(IceaPipelineSnapshot.objects.filter(id=running_snapshot.id).exists())
        self.assertFalse(IceaPipelineEvent.objects.filter(id=event.id).exists())
        self.assertTrue(IceaOutboundEvent.objects.filter(id=current.id).exists())
        self.assertTrue(IceaBridgeRequest.objects.filter(id=current_bridge.id).exists())
        self.assertTrue(IceaPipelineSnapshot.objects.filter(id=current_snapshot.id).exists())
        self.assertTrue(IceaPipelineEvent.objects.filter(id=current_event.id).exists())
        call_command('prune_sensitive_records', bundle_days=1, technical_days=1)
        self.assertEqual(IceaOutboundEvent.objects.count(), 1)
        self.assertEqual(IceaBridgeRequest.objects.count(), 1)
        self.assertEqual(IceaPipelineSnapshot.objects.count(), 1)
        self.assertEqual(IceaPipelineEvent.objects.count(), 1)

    @patch.dict(os.environ, {'ICEA_WEBHOOK_ENABLED': 'true', 'ENABLE_ICEA_BRIDGE': 'true',
                             'ENABLE_ICEA_IMMEDIATE_SCORING': 'true'}, clear=False)
    @patch('backend.api.views._create_audit_event_for_transaction', return_value=True)
    @patch('backend.api.views._post_transaction_to_fhir')
    @patch('backend.api.icea_client._post_to_icea')
    def test_legacy_fhir_confirms_without_icea_backlog(self, icea_http, fhir_post, _audit):
        fhir_post.return_value = build_fhir_response()
        client = APIClient()
        authenticate_api_client(client, sub='auth0|retention', unit_ids=['icu-a'])
        response = client.post(reverse('fhir-transaction'),
                               build_icea_bundle(bundle_id='bundle-legacy-block', patient_id='pat-synthetic'),
                               format='json', HTTP_IDEMPOTENCY_KEY='pat-synthetic-request')
        self.assertEqual(response.status_code, 201)
        self.assertEqual(HandoverBundleRecord.objects.count(), 1)
        self.assertEqual(IceaOutboundEvent.objects.count(), 0)
        self.assertEqual(IceaBridgeRequest.objects.count(), 0)
        self.assertEqual(IceaPipelineSnapshot.objects.count(), 0)
        self.assertEqual(IceaPipelineEvent.objects.count(), 0)
        replay = client.post(reverse('fhir-transaction'),
                             build_icea_bundle(bundle_id='bundle-legacy-block', patient_id='pat-synthetic'),
                             format='json', HTTP_IDEMPOTENCY_KEY='pat-synthetic-request')
        self.assertEqual(replay.status_code, 201)
        self.assertEqual(fhir_post.call_count, 1)
        self.assertEqual(IceaOutboundEvent.objects.count(), 0)
        icea_http.assert_not_called()

    @patch.dict(os.environ, {'ICEA_WEBHOOK_ENABLED': 'true', 'ENABLE_ICEA_BRIDGE': 'true',
                             'ENABLE_ICEA_IMMEDIATE_SCORING': 'true'}, clear=False)
    @patch('backend.api.icea_bridge_service.is_pilot_feature_enabled', return_value=True)
    @patch('backend.api.icea_pipeline.IceaPipelineService._get_access_token')
    @patch('backend.api.icea_bridge_service.httpx.request')
    def test_direct_legacy_producers_cannot_recreate_pruned_rows(self, http, token, _pilot):
        bundle = build_icea_bundle(bundle_id='bundle-legacy-direct', patient_id='pat-synthetic')
        request = RequestFactory().post('/api/fhir/transaction',
                                        HTTP_IDEMPOTENCY_KEY='pat-synthetic-request', HTTP_X_UNIT_ID='icu-a')
        envelope, metadata = encrypt_bundle_document(bundle)
        record = HandoverBundleRecord.objects.create(
            bundle_id='bundle-legacy-direct', request_id='pat-synthetic-request',
            patient_id='pat-synthetic', unit_id='icu-a', bundle_json=envelope,
            encryption_metadata=metadata, status=HandoverBundleRecord.STATUS_SUCCEEDED,
            expires_at=HandoverBundleRecord.default_expiry())
        historical = IceaOutboundEvent.objects.create(
            request_id='pat-synthetic-request', idempotency_key='pat-synthetic-request',
            bundle_id='bundle-legacy-direct', patient_id='pat-synthetic', unit_id='icu-a',
            payload_json={'patientId': 'pat-synthetic'}, status=IceaOutboundEvent.STATUS_RETRY,
        )
        IceaOutboundEvent.objects.filter(id=historical.id).update(created_at=timezone.now() - timedelta(days=3))
        call_command('prune_sensitive_records', bundle_days=1, technical_days=1)
        self.assertFalse(IceaOutboundEvent.objects.filter(id=historical.id).exists())
        for _ in range(2):
            self.assertIsNone(enqueue_icea_outbound_event_for_transaction(bundle=bundle, request=request))
            self.assertIsNone(ensure_pipeline_snapshot_from_bundle(bundle=bundle, request=request))
            self.assertIsNone(enqueue_icea_bridge_request_for_bundle_record(
                record=record, scoring_mode=IceaBridgeRequest.SCORING_MODE_IMMEDIATE, force_delivery=True))
            with self.assertRaises(IceaPipelineConfigurationError):
                _upsert_bridge_request(request_id='pat-synthetic-request',
                                       scoring_mode=IceaBridgeRequest.SCORING_MODE_IMMEDIATE, payload={})
            self.assertIsNone(record_status_refresh(
                selectors={'requestId': 'pat-synthetic-request'}, payload={'status': 'accepted'}))
            with self.assertRaises(IceaPipelineConfigurationError):
                record_pipeline_activity(request_id='pat-synthetic-request', stage='score',
                                         status='accepted', source='manual-action')
            bundle['meta'] = {'tag': [{'code': 'changed'}]}
        other_operation = RequestFactory().post('/api/fhir/transaction',
                                                HTTP_IDEMPOTENCY_KEY='pat-synthetic-request-2')
        self.assertIsNone(enqueue_icea_outbound_event_for_transaction(bundle=bundle, request=other_operation))
        self.assertEqual(IceaOutboundEvent.objects.count(), 0)
        self.assertEqual(IceaBridgeRequest.objects.count(), 0)
        self.assertEqual(IceaPipelineSnapshot.objects.count(), 0)
        self.assertNotIn('pat-synthetic', json.dumps(list(IceaOutboundEvent.objects.values())))
        token.assert_not_called()
        http.assert_not_called()


class LegacyIceaPruneRaceTests(TransactionTestCase):
    def test_prune_during_direct_enqueue_cannot_restore_identifying_row(self):
        old = IceaOutboundEvent.objects.create(
            request_id='pat-synthetic-race', idempotency_key='pat-synthetic-race',
            bundle_id='bundle-race', patient_id='pat-synthetic', unit_id='icu-a',
            payload_json={'patientId': 'pat-synthetic'}, status=IceaOutboundEvent.STATUS_RETRY,
        )
        IceaOutboundEvent.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(days=3))
        entered_guard = threading.Event()
        continue_enqueue = threading.Event()
        request = RequestFactory().post('/api/fhir/transaction', HTTP_IDEMPOTENCY_KEY='pat-synthetic-race')
        from backend.api.icea_client import icea_legacy_admission_blocked

        def guarded():
            entered_guard.set()
            if not continue_enqueue.wait(5):
                raise AssertionError('The concurrent prune did not release the producer')
            return icea_legacy_admission_blocked()

        with patch('backend.api.icea.icea_legacy_admission_blocked', side_effect=guarded):
            with ThreadPoolExecutor(max_workers=1) as executor:
                future = executor.submit(enqueue_icea_outbound_event_for_transaction,
                                         bundle=build_icea_bundle(patient_id='pat-synthetic'), request=request)
                self.assertTrue(entered_guard.wait(5))
                try:
                    call_command('prune_sensitive_records', bundle_days=1, technical_days=1)
                finally:
                    continue_enqueue.set()
                self.assertIsNone(future.result(timeout=5))
        self.assertEqual(IceaOutboundEvent.objects.count(), 0)


class IceaBridgePayloadMinimizationTests(TestCase):
    def test_bridge_payload_drops_free_text_diagnosis_labels_and_risk_names(self):
        bundle = build_icea_bundle(bundle_id='bundle-min-001', patient_id='pat-min-001', unit_id='icu-a')
        bundle['entry'].append(
            {
                'resource': {
                    'resourceType': 'Condition',
                    'category': [{'coding': [{'display': 'Risk'}]}],
                    'code': {
                        'text': 'Fall risk',
                        'coding': [{'system': 'http://snomed.info/sct', 'code': '248244005', 'display': 'Risk for falls'}],
                    },
                }
            }
        )

        payload = build_icea_bridge_payload(
            bundle,
            request_id='req-min-001',
            scoring_mode='immediate_provisional',
            unit_id='icu-a',
        )

        self.assertNotIn('display', payload['caseMix']['diagnoses'][0])
        self.assertEqual(payload['caseMix']['riskFlags'], ['248244005'])
        self.assertNotIn('Fall risk', json.dumps(payload, ensure_ascii=False))

