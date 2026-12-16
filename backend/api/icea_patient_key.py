"""Local candidate ICEA pseudonyms. No active delivery path imports this module."""

import base64
import hashlib
import hmac
import os
import re
from typing import Any

from django.conf import settings

from .models import IceaBridgeRequest, IceaOutboundEvent, IceaPipelineSnapshot


PATIENT_DOMAIN = b'HANDOVER/ICEA/patient/v1'
ROW_DOMAIN = b'HANDOVER/ICEA/row/v1'
EPISODE_DOMAIN = b'HANDOVER/ICEA/episode/v1'
KEY_ENV = 'ICEA_PATIENT_KEY_HMAC_KEY'


def _dedicated_key(key_material: str | None = None) -> bytes:
    encoded = os.getenv(KEY_ENV) if key_material is None else key_material
    if not encoded or not re.fullmatch(r'[A-Za-z0-9_-]+={0,2}', encoded):
        raise ValueError('icea_patient_key_unavailable')
    try:
        key = base64.b64decode(encoded + '=' * (-len(encoded) % 4), altchars=b'-_', validate=True)
    except (ValueError, base64.binascii.Error) as exc:
        raise ValueError('icea_patient_key_unavailable') from exc
    if len(key) < 32 or encoded == settings.SECRET_KEY or key == settings.SECRET_KEY.encode():
        raise ValueError('icea_patient_key_unavailable')
    return key


def derive_patient_key(patient_id: str, *, domain: bytes = PATIENT_DOMAIN, key_material: str | None = None) -> str:
    if not isinstance(patient_id, str) or not patient_id.strip() or patient_id.strip().lower() == 'unknown':
        raise ValueError('icea_patient_identity_unavailable')
    if not domain or not isinstance(domain, bytes):
        raise ValueError('icea_patient_domain_invalid')
    digest = hmac.new(_dedicated_key(key_material), domain + b'\0' + patient_id.encode('utf-8'), hashlib.sha256)
    return 'icea1_' + digest.hexdigest()


def build_candidate_scoring_row(bridge_request: IceaBridgeRequest) -> dict[str, Any]:
    """Build an allowlisted shadow row without changing the active bridge sender."""
    from .icea_bridge_service import _build_icea_plus_score_row

    payload = bridge_request.payload_json if isinstance(bridge_request.payload_json, dict) else {}
    identity = payload.get('identity') if isinstance(payload.get('identity'), dict) else {}
    patient_id = identity.get('patientId')
    if not isinstance(patient_id, str) or patient_id != bridge_request.patient_id:
        raise ValueError('icea_patient_identity_unavailable')
    patient_key = derive_patient_key(patient_id)
    if bridge_request.patient_key and bridge_request.patient_key != patient_key:
        raise ValueError('icea_patient_key_mismatch')

    source = _build_icea_plus_score_row(payload, bridge_request=bridge_request)
    row_token = hmac.new(
        _dedicated_key(),
        ROW_DOMAIN + b'\0' + bridge_request.bridge_request_id.encode('utf-8'),
        hashlib.sha256,
    ).hexdigest()
    episode_source = identity.get('episodeId') or identity.get('encounterId') or identity.get('bundleId')
    if not isinstance(episode_source, str) or not episode_source:
        raise ValueError('icea_episode_identity_unavailable')
    episode_token = hmac.new(
        _dedicated_key(), EPISODE_DOMAIN + b'\0' + episode_source.encode('utf-8'), hashlib.sha256,
    ).hexdigest()
    row = {
        key: source[key]
        for key in (
            'contract_version', 'source_repo', 'source_grain', 'unit_id',
            'clinical_timestamp', 'recorded_timestamp', 'features',
            'missingness_flags', 'shadow_mode', 'non_individual_use',
            'window_start', 'window_end', 'start_dt', 'end_dt',
        )
        if key in source
    }
    row.update(source['features'])
    row['row_id'] = f"{source['source_grain']}:{row_token}"
    row['episode_id'] = f'icea_episode1_{episode_token}'
    row['patient_key'] = patient_key
    return row


def backfill_patient_keys(*, apply: bool = False) -> dict[str, tuple[int, int]]:
    """Count or fill nullable keys without touching legacy payloads or delivery state."""
    _dedicated_key()  # Fail before scanning or writing if configuration is absent.
    counts: dict[str, tuple[int, int]] = {}
    for model in (IceaOutboundEvent, IceaBridgeRequest, IceaPipelineSnapshot):
        eligible = skipped = 0
        fields = ('pk', 'patient_id') if model is IceaPipelineSnapshot else ('pk', 'patient_id', 'payload_json')
        rows = model.objects.filter(patient_key__isnull=True).only(*fields)
        for record in rows.iterator(chunk_size=200):
            patient_id = record.patient_id
            try:
                patient_key = derive_patient_key(patient_id)
            except ValueError:
                skipped += 1
                continue
            # The stored direct ID and payload must agree before keying legacy rows.
            if model is IceaOutboundEvent:
                payload = record.payload_json
                if not isinstance(payload, dict) or payload.get('patientId') != patient_id:
                    skipped += 1
                    continue
            elif model is IceaBridgeRequest:
                payload = record.payload_json
                identity = payload.get('identity') if isinstance(payload, dict) else None
                if not isinstance(identity, dict) or identity.get('patientId') != patient_id:
                    skipped += 1
                    continue
            eligible += 1
            if apply:
                model.objects.filter(pk=record.pk, patient_key__isnull=True).update(patient_key=patient_key)
        counts[model.__name__] = (eligible, skipped)
    return counts
