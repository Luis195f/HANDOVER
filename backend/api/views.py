import copy
import datetime
import hashlib
import json
import logging
import math
import os
import re
import sys
import uuid
import httpx
from typing import Any, Dict, Optional, Tuple, Type
from urllib.parse import quote, unquote

from django.http import HttpRequest, HttpResponse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.conf import settings
from django.db import DatabaseError, IntegrityError, OperationalError, connection, transaction
from django.db.models import CharField, Count, FloatField, Sum
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast, Lower
from rest_framework import serializers
from rest_framework.parsers import JSONParser
from rest_framework.permissions import IsAuthenticated, AllowAny
from rest_framework.exceptions import PermissionDenied
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response
from rest_framework.views import APIView
from backend.audit.service import emit_audit_event
from backend.signature import (
    SignatureSettings,
    SignatureOperationError,
    SignatureVerificationError,
    classify_bundle_signature,
    load_settings,
    record_signature_audit,
    sign_bundle,
    verify_bundle_signature,
)
from backend.api.audit_pseudonymization import (
    AUDIT_PATIENT_KEY_PATTERN,
    LEGACY_AUDIT_PATIENT_KEY_PATTERN,
    build_audit_patient_key,
    sanitize_client_audit_meta,
)
from backend.security.auth import Auth0JWTAuthentication
from backend.api.clinical_storage import ClinicalBundleStorageError, decrypt_bundle_document
from backend.api.models import (
    ClientAuditEvent, HandoverBundleRecord, IceaBridgeRequest, IceaOutboundEvent,
    IceaPipelineSnapshot, Patient as LocalPatient,
)
from backend.api.views_catalogs import NandaCatalogView, NicCatalogView, NocCatalogView
from backend.api.icea import (
    _extract_unit_from_extensions,
    _extract_unit_from_roles,
    _extract_unit_from_signatures,
    _resource_index,
    enqueue_icea_outbound_event_for_transaction,
)
from backend.api.icea_bridge_service import (
    _scoring_feature_key, enqueue_icea_bridge_request_for_transaction, load_icea_bridge_settings,
)
from backend.api.icea_client import icea_legacy_admission_blocked, load_icea_webhook_settings
from backend.api.pilot_control import exception_handover_test_enabled, is_pilot_feature_enabled
from backend.api.icea_pipeline import ensure_pipeline_snapshot_from_bundle
from backend.api.icea_transaction import (
    TransactionIntentConflict,
    claim_transaction_effects,
    claim_transaction_intent,
    has_transaction_intent,
    persist_handover_bundle_record,
    persist_successful_transaction_icea_side_effects,
    transition_transaction_intent,
)
from backend.audit.utils import canonical_json
from backend.audit.models import AuditEvent
from backend.api.etl_access import get_claims_from_request as _get_claims_from_request
from backend.api.etl_permissions import ClientCredentialsEtlPermission
from backend.security.permissions import ClinicianAuditPermission, IsAdminOrSupervisor
from backend.security.permissions_roles import HasAnyRole
from backend.security.roles import extract_roles
from backend.security.scope_permissions import (
    HasAllScopes,
    HasAnyScope,
    _extract_permissions_from_request,
)
from backend.security.scopes import CLINICAL_SCOPES, FHIR_PROFILES

# ---------------------------------------------------------------------
# FHIR Parser/Renderer (fallback seguro)
# ---------------------------------------------------------------------
try:
    from backend.api.fhir import FHIRJSONParser, FHIRJSONRenderer 
except Exception:
    FHIRJSONParser = JSONParser
    FHIRJSONRenderer = JSONRenderer


class AuthenticatedAPIView(APIView):
    authentication_classes = [Auth0JWTAuthentication]
    permission_classes = [IsAuthenticated]
    parser_classes = [FHIRJSONParser, JSONParser]
    renderer_classes = [FHIRJSONRenderer, JSONRenderer]

    @staticmethod
    def _running_tests() -> bool:
        return (
            "PYTEST_CURRENT_TEST" in os.environ
            or any("pytest" in str(arg).strip().lower() for arg in sys.argv if str(arg).strip())
            or any(str(arg).strip().lower() == "test" for arg in sys.argv if str(arg).strip())
        )

    @staticmethod
    def _local_auth_bypass_allowed() -> bool:
        return bool(getattr(settings, "HANDOVER_LOCAL_AUTH_BYPASS_ALLOWED", False)) and not bool(
            getattr(settings, "AUTH0_CONFIGURED", False)
        )

    def get_permissions(self):
        # Tests remain the only non-local bypass for this base view.
        if self._running_tests():
            return [AllowAny()]

        # Local debug may stay open explicitly, but never serious envs.
        if self._local_auth_bypass_allowed():
            return [AllowAny()]

        return super().get_permissions()

    def get_authenticators(self):
        if self._running_tests():
            return []

        if self._local_auth_bypass_allowed():
            return []

        classes = [a for a in self.authentication_classes if a is not None]
        return [auth() for auth in classes]

AuthenticatedApiView = AuthenticatedAPIView

logger = logging.getLogger(__name__)

FHIR_TRANSACTION_ALLOWED_ROLES = ("nurse", "supervisor", "admin")
FHIR_TRANSACTION_REQUIRED_SCOPES = ("fhir:transaction", "handover:write")

CLIENT_AUDIT_ALLOWED_FIELDS = {"type", "at", "patientKey", "userId", "unitId", "shiftCode", "meta"}
CLIENT_AUDIT_FORBIDDEN_FIELDS = {"patientid", "patient", "payload", "sbar", "note", "text", "details", "context"}
CLIENT_AUDIT_ALLOWED_TYPES = {"patient_open", "patient_edit", "handover_signed"}


_persist_handover_bundle_record = persist_handover_bundle_record


def _normalize_client_audit_key(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").strip().lower())


def _contains_forbidden_audit_meta(value: Any) -> bool:
    if isinstance(value, dict):
        for key, raw_value in value.items():
            normalized_key = _normalize_client_audit_key(key)
            if normalized_key in CLIENT_AUDIT_FORBIDDEN_FIELDS:
                return True
            if normalized_key.endswith(("patientid", "patientkey", "patientreference", "patientref")):
                return True
            if _contains_forbidden_audit_meta(raw_value):
                return True
        return False

    if isinstance(value, list):
        return any(_contains_forbidden_audit_meta(item) for item in value)

    if isinstance(value, str):
        return value.strip().startswith("Patient/")

    return False


class ClientAuditEventWriteSerializer(serializers.Serializer):
    type = serializers.ChoiceField(choices=sorted(CLIENT_AUDIT_ALLOWED_TYPES))
    at = serializers.DateTimeField(required=False)
    patientKey = serializers.CharField(required=False, allow_blank=True, max_length=255)
    userId = serializers.CharField(max_length=255)
    unitId = serializers.CharField(required=False, allow_blank=True, max_length=255)
    shiftCode = serializers.CharField(required=False, allow_blank=True, max_length=64)
    meta = serializers.JSONField(required=False)

    default_error_messages = {
        "invalid_payload": "Invalid audit payload.",
    }

    def validate_patientKey(self, value: str) -> str:
        candidate = value.strip()
        if not candidate:
            return ""
        # Compatibilidad temporal: el móvil aún emite ptk_ legacy y el backend lo canoniza a ptk2_* al persistir.
        if AUDIT_PATIENT_KEY_PATTERN.fullmatch(candidate) or LEGACY_AUDIT_PATIENT_KEY_PATTERN.fullmatch(candidate):
            return candidate
        self.fail("invalid_payload")

    def validate_meta(self, value: Any) -> Any:
        if value is None:
            return None
        if not isinstance(value, dict):
            self.fail("invalid_payload")
        if _contains_forbidden_audit_meta(value):
            self.fail("invalid_payload")

        sanitized = sanitize_client_audit_meta(value)
        if sanitized is None and not value:
            return None
        if sanitized != value:
            self.fail("invalid_payload")
        return sanitized

    def validate(self, attrs: Dict[str, Any]) -> Dict[str, Any]:
        if not isinstance(self.initial_data, dict):
            self.fail("invalid_payload")
        extra = set(self.initial_data.keys()) - CLIENT_AUDIT_ALLOWED_FIELDS
        if extra:
            self.fail("invalid_payload")
        forbidden_hits = [
            key for key in self.initial_data if _normalize_client_audit_key(key) in CLIENT_AUDIT_FORBIDDEN_FIELDS
        ]
        if forbidden_hits:
            self.fail("invalid_payload")
        return attrs


def _resolve_persisted_handover_bundle(record: HandoverBundleRecord) -> dict[str, Any]:
    try:
        return decrypt_bundle_document(record.bundle_json, encryption_metadata=record.encryption_metadata)
    except ClinicalBundleStorageError:
        logger.warning(
            "Persisted handover bundle could not be decrypted",
            extra={"bundle_id": record.bundle_id, "request_id": record.request_id},
        )
        raise


def _claims_text_list(value: Any) -> list[str]:
    if isinstance(value, (list, tuple, set)):
        return [str(item).strip() for item in value if str(item).strip()]
    if isinstance(value, str):
        return [item.strip() for item in value.replace(",", " ").split() if item.strip()]
    return []


def _extract_authorized_unit_ids(claims: dict[str, Any]) -> set[str]:
    authorized_units: set[str] = set()
    for key in ("unitIds", "units", "https://handover/unitIds", "https://handoverpro/unitIds"):
        for unit_id in _claims_text_list(claims.get(key)):
            authorized_units.add(unit_id)
    return authorized_units


def _unit_scope_error_response(*, detail: str, code: str, status: int = 403) -> Response:
    return Response({"detail": detail, "code": code}, status=status)


def _resolve_unit_scope(
    request: HttpRequest,
    *,
    requested_unit: str | None,
    scope_unavailable_detail: str,
    scope_unavailable_code: str,
    forbidden_detail: str,
    forbidden_code: str,
    required_unit_detail: str | None = None,
    required_unit_code: str | None = None,
) -> tuple[set[str] | None, Response | None]:
    claims = _get_claims_from_request(request) or {}
    if not isinstance(claims, dict):
        return None, _unit_scope_error_response(
            detail=scope_unavailable_detail,
            code=scope_unavailable_code,
        )

    roles = extract_roles(claims)
    if "admin" in roles:
        return None, None

    authorized_unit_ids = _extract_authorized_unit_ids(claims)
    if not authorized_unit_ids:
        return None, _unit_scope_error_response(
            detail=scope_unavailable_detail,
            code=scope_unavailable_code,
        )

    normalized_requested_unit = str(requested_unit or "").strip()
    if required_unit_code and required_unit_detail and not normalized_requested_unit:
        return None, _unit_scope_error_response(
            detail=required_unit_detail,
            code=required_unit_code,
        )

    if normalized_requested_unit and normalized_requested_unit not in authorized_unit_ids:
        return None, _unit_scope_error_response(
            detail=forbidden_detail,
            code=forbidden_code,
        )

    return authorized_unit_ids, None


def _normalize_optional_unit_id(value: Any) -> str | None:
    normalized = str(value or "").strip()
    return normalized or None


def _collect_bundle_patient_unit_ids(resources: list[dict[str, Any]]) -> set[str]:
    unit_ids: set[str] = set()
    for resource in resources:
        if resource.get("resourceType") != "Patient":
            continue
        unit_ids.update(_extract_patient_resource_unit_ids(resource))
    return unit_ids


def _resolve_fhir_transaction_unit_scope(
    request: HttpRequest,
    *,
    bundle: dict[str, Any],
) -> tuple[str | None, Response | None]:
    requested_unit = _normalize_optional_unit_id(request.headers.get("X-Unit-Id"))
    resources, full_url_map = _resource_index(bundle)

    bundle_unit_evidence: list[tuple[str, str]] = []
    for source, candidate in (
        ("signature", _extract_unit_from_signatures(bundle, full_url_map)),
        ("extension", _extract_unit_from_extensions(resources)),
        ("role", _extract_unit_from_roles(resources, full_url_map)),
    ):
        normalized_candidate = _normalize_optional_unit_id(candidate)
        if normalized_candidate:
            bundle_unit_evidence.append((source, normalized_candidate))

    patient_unit_ids = _collect_bundle_patient_unit_ids(resources)
    if len(patient_unit_ids) > 1:
        return None, _unit_scope_error_response(
            detail="FHIR transaction unit evidence is inconsistent.",
            code="fhir_transaction_unit_mismatch",
            status=400,
        )
    if len(patient_unit_ids) == 1:
        bundle_unit_evidence.append(("patient", next(iter(patient_unit_ids))))

    bundle_units = {unit_id for _source, unit_id in bundle_unit_evidence}
    if len(bundle_units) > 1:
        return None, _unit_scope_error_response(
            detail="FHIR transaction unit evidence is inconsistent.",
            code="fhir_transaction_unit_mismatch",
            status=400,
        )

    bundle_unit = next(iter(bundle_units), None)
    if requested_unit and bundle_unit and requested_unit != bundle_unit:
        return None, _unit_scope_error_response(
            detail="FHIR transaction unit selector does not match Bundle evidence.",
            code="fhir_transaction_unit_mismatch",
            status=400,
        )

    resolved_unit = requested_unit or bundle_unit
    if not resolved_unit:
        return None, _unit_scope_error_response(
            detail="FHIR transaction unit could not be resolved authoritatively.",
            code="fhir_transaction_unit_resolution_failed",
            status=400,
        )

    _, scope_error = _resolve_unit_scope(
        request,
        requested_unit=resolved_unit,
        scope_unavailable_detail="Authorized unit scope is required for clinical FHIR writes.",
        scope_unavailable_code="fhir_transaction_unit_scope_unavailable",
        forbidden_detail="Requested clinical write is outside your authorized unit scope.",
        forbidden_code="fhir_transaction_forbidden_unit",
    )
    if scope_error is not None:
        return None, scope_error

    return resolved_unit, None


def _build_empty_searchset_bundle() -> dict[str, Any]:
    return {
        "resourceType": "Bundle",
        "type": "searchset",
        "total": 0,
        "entry": [],
    }


def _extract_patient_resource_unit_ids(resource: object) -> set[str]:
    if not isinstance(resource, dict):
        return set()

    unit_ids: set[str] = set()
    direct_unit = str(resource.get("unit") or "").strip()
    if direct_unit:
        unit_ids.add(direct_unit)

    managing_organization = resource.get("managingOrganization")
    if isinstance(managing_organization, dict):
        identifier = managing_organization.get("identifier")
        if isinstance(identifier, dict) and identifier.get("system") == "urn:handover:unit-id":
            value = str(identifier.get("value") or "").strip()
            if value:
                unit_ids.add(value)

        reference = str(managing_organization.get("reference") or "").strip()
        if reference:
            match = re.search(r"(?:^|/)Organization/([^/?#]+)(?:/_history/[^/?#]+)?$", reference)
            if match:
                unit_ids.add(unquote(match.group(1)))

    for extension in resource.get("extension") or []:
        if not isinstance(extension, dict):
            continue
        url = str(extension.get("url") or "").strip().lower()
        if not url.endswith("/unit-id"):
            continue
        for key in ("valueString", "valueCode", "valueId"):
            value = str(extension.get(key) or "").strip()
            if value:
                unit_ids.add(value)

    return unit_ids


def _filter_patient_bundle_to_authorized_units(
    bundle: object,
    *,
    authorized_unit_ids: set[str] | None,
) -> dict[str, Any]:
    if not isinstance(bundle, dict):
        return _build_empty_searchset_bundle()
    if authorized_unit_ids is None:
        return bundle

    filtered_entries: list[dict[str, Any]] = []
    seen_resource_ids: set[str] = set()
    for entry in bundle.get("entry") or []:
        if not isinstance(entry, dict):
            continue
        resource = entry.get("resource")
        if not isinstance(resource, dict) or resource.get("resourceType") != "Patient":
            continue
        resource_unit_ids = _extract_patient_resource_unit_ids(resource)
        if len(resource_unit_ids) != 1 or not resource_unit_ids.issubset(authorized_unit_ids):
            continue

        resource_id = ""
        if isinstance(resource, dict):
            resource_id = str(resource.get("id") or "").strip()
        if resource_id and resource_id in seen_resource_ids:
            continue
        if resource_id:
            seen_resource_ids.add(resource_id)
        filtered_entries.append(entry)

    filtered_bundle = dict(bundle)
    filtered_bundle["type"] = str(bundle.get("type") or "searchset")
    filtered_bundle["entry"] = filtered_entries
    filtered_bundle["total"] = len(filtered_entries)
    return filtered_bundle


def _merge_patient_search_bundles(bundles: list[dict[str, Any]]) -> dict[str, Any]:
    merged_bundle = _build_empty_searchset_bundle()
    merged_entries: list[dict[str, Any]] = []
    seen_resource_ids: set[str] = set()

    for bundle in bundles:
        if not isinstance(bundle, dict):
            continue
        for entry in bundle.get("entry") or []:
            if not isinstance(entry, dict):
                continue
            resource = entry.get("resource")
            resource_id = ""
            if isinstance(resource, dict):
                resource_id = str(resource.get("id") or "").strip()
            if resource_id and resource_id in seen_resource_ids:
                continue
            if resource_id:
                seen_resource_ids.add(resource_id)
            merged_entries.append(entry)

    merged_bundle["entry"] = merged_entries
    merged_bundle["total"] = len(merged_entries)
    return merged_bundle


def _resolve_patient_unit_scope(
    request: HttpRequest,
    *,
    requested_unit: str | None,
) -> tuple[set[str] | None, Response | None]:
    return _resolve_unit_scope(
        request,
        requested_unit=requested_unit,
        scope_unavailable_detail="Patient scope could not be resolved for this token.",
        scope_unavailable_code="patients_unit_scope_unavailable",
        forbidden_detail="Requested unit is outside your authorized scope.",
        forbidden_code="patients_forbidden_unit",
    )


def _post_transaction_to_fhir(*args, **kwargs):
    return httpx.post(*args, **kwargs)


def _transaction_unknown_response() -> Response:
    return Response(
        {"code": "transaction_unknown", "detail": "FHIR transaction outcome requires reconciliation."},
        status=503,
    )


def _reconcile_transaction_record(record: HandoverBundleRecord, request: HttpRequest) -> dict[str, Any] | None:
    if record.bundle_json is None:
        return None
    try:
        bundle = _resolve_persisted_handover_bundle(record)
        compositions = [
            entry.get('resource') for entry in bundle.get('entry', [])
            if isinstance(entry, dict) and isinstance(entry.get('resource'), dict)
            and entry['resource'].get('resourceType') == 'Composition'
        ]
        if len(compositions) != 1:
            return None
        marker = compositions[0].get('identifier')
        if not isinstance(marker, dict) or marker.get('system') != 'urn:handover:transaction-composition':
            return None
        marker_value = marker.get('value')
        if not isinstance(marker_value, str) or not marker_value:
            return None
        headers = get_fhir_headers(request)
        base = FHIR_BASE.rstrip('/')
        capability = httpx.get(f'{base}/metadata', headers=headers, timeout=15)
        if capability.status_code != 200:
            return None
        statement = capability.json()
        supported = any(
            resource.get('type') == 'Composition'
            and any(param.get('name') == 'identifier' for param in resource.get('searchParam', []))
            for rest in statement.get('rest', []) if rest.get('mode') == 'server'
            for resource in rest.get('resource', [])
        )
        if not supported:
            return None
        search = httpx.get(
            f'{base}/Composition', headers=headers, timeout=15,
            params={'identifier': f"{marker['system']}|{marker_value}", '_count': 2},
        )
        if search.status_code != 200:
            return None
        result = search.json()
        entries = result.get('entry') if isinstance(result, dict) else None
        if result.get('resourceType') != 'Bundle' or result.get('total') != 1 or not isinstance(entries, list) or len(entries) != 1:
            return None
        found = entries[0].get('resource') if isinstance(entries[0], dict) else None
        if not isinstance(found, dict) or found.get('resourceType') != 'Composition' or found.get('identifier') != marker:
            return None
        location = f"Composition/{found['id']}" if isinstance(found.get('id'), str) and found['id'] else None
        if location is None:
            return None
        return {'resourceType': 'Bundle', 'type': 'transaction-response', 'entry': [
            {'response': {'status': '200 OK', 'location': location}},
        ]}
    except (ClinicalBundleStorageError, httpx.HTTPError, ValueError, TypeError, AttributeError, KeyError):
        return None


def _complete_transaction_side_effects(
    request: HttpRequest, *, record: HandoverBundleRecord, bundle: dict[str, Any], user_id: str, unit_id: str,
    automatic: bool = False,
) -> None:
    claimed_at = claim_transaction_effects(record)
    if claimed_at is None:
        return
    record.refresh_from_db()
    completed = dict(record.effects_completed or {})

    def mark_complete(name: str) -> None:
        completed[name] = True
        record.effects_completed = dict(completed)
        record.effects_pending = not all(completed.get(part) for part in ('audit_local', 'closure', 'icea', 'audit_fhir'))
        updated = HandoverBundleRecord.objects.filter(pk=record.pk, effects_claimed_at=claimed_at).update(
            effects_completed=record.effects_completed, effects_pending=record.effects_pending,
        )
        if not updated:
            raise DatabaseError('Transaction effects lease was superseded')

    try:
        if not completed.get('audit_local') and user_id:
            with transaction.atomic():
                audit_query = AuditEvent.objects.filter(
                    event_type='fhir_transaction', resource_id=_get_bundle_identifier_value(bundle),
                    status='success', user_sub=user_id,
                )
                if not audit_query.exists():
                    _emit_bundle_audit(
                        request=request, payload_obj=bundle, status='success',
                        http_status=record.response_status or 200,
                        resource_id=_get_bundle_identifier_value(bundle), user_sub=user_id,
                    )
                if audit_query.exists():
                    mark_complete('audit_local')
        if not completed.get('closure'):
            with transaction.atomic():
                closure_key = _get_bundle_identifier_value(bundle)
                if not _bundle_is_final_handover(bundle):
                    mark_complete('closure')
                elif closure_key:
                    audit_query = AuditEvent.objects.filter(
                        event_type='handover_closure_attestation', resource_id=closure_key, status='success',
                    )
                    if not audit_query.exists():
                        _emit_handover_closure_attestation_event(
                            request, bundle=bundle, user_id=user_id, unit_id=unit_id,
                        )
                    if audit_query.exists():
                        mark_complete('closure')

        if not completed.get('icea') and icea_legacy_admission_blocked():
            # The clinical transaction is confirmed; legacy analytics are
            # deliberately not queued for later delivery.
            mark_complete('icea')
        if not completed.get('icea'):
            try:
                persist_successful_transaction_icea_side_effects(
                    bundle=bundle, request=request,
                    outbox_callback=enqueue_icea_outbound_event_for_transaction,
                    persist_bundle_record=_persist_handover_bundle_record,
                    snapshot_callback=ensure_pipeline_snapshot_from_bundle,
                    bridge_callback=enqueue_icea_bridge_request_for_transaction,
                )
                mode = IceaBridgeRequest.SCORING_MODE_IMMEDIATE
                bridge_settings = load_icea_bridge_settings()
                needs_bridge = bridge_settings.enabled and bridge_settings.allows_mode(mode) and (
                    is_pilot_feature_enabled('icea_bridge', unit_id=unit_id)
                    and is_pilot_feature_enabled(_scoring_feature_key(mode), unit_id=unit_id)
                )
                has_snapshot = IceaPipelineSnapshot.objects.filter(request_id=record.request_id).exists()
                has_outbox = not load_icea_webhook_settings().enabled or IceaOutboundEvent.objects.filter(
                    request_id=record.request_id,
                ).exists()
                has_bridge = not needs_bridge or IceaBridgeRequest.objects.filter(
                    request_id=record.request_id, scoring_mode=mode,
                ).exists()
                if has_snapshot and has_outbox and has_bridge:
                    mark_complete('icea')
            except Exception:
                logger.exception('Local transaction effects remain pending')

        if not completed.get('audit_fhir'):
            if not user_id:
                record.effects_last_error = 'original_actor_unverified'
            elif automatic:
                record.effects_last_error = 'fhir_service_credentials_unavailable'
            elif _create_audit_event_for_transaction(request, bundle=bundle, user_id=user_id, unit_id=unit_id):
                mark_complete('audit_fhir')
    finally:
        remaining = HandoverBundleRecord.objects.filter(pk=record.pk, effects_claimed_at=claimed_at).first()
        if remaining and automatic and remaining.effects_pending:
            attempts = min(remaining.effects_attempts + 1, 8)
            error_code = (
                'original_actor_unverified' if not user_id else
                'fhir_service_credentials_unavailable'
                if all(remaining.effects_completed.get(part) for part in ('audit_local', 'closure', 'icea'))
                else 'local_effects_pending'
            )
            HandoverBundleRecord.objects.filter(pk=record.pk, effects_claimed_at=claimed_at).update(
                effects_attempts=8 if error_code != 'local_effects_pending' else attempts,
                effects_next_retry_at=timezone.now() + datetime.timedelta(seconds=min(30 * 2 ** (attempts - 1), 3600)),
                effects_last_error=error_code,
            )
        HandoverBundleRecord.objects.filter(pk=record.pk, effects_claimed_at=claimed_at).update(
            effects_claimed_at=None,
            **({'effects_attempts': 0, 'effects_next_retry_at': None, 'effects_last_error': ''}
               if remaining and not remaining.effects_pending else {}),
        )

def _local_registry_not_ready_response() -> Response:
    return Response(
        {
            "detail": "Local registry DB not initialized. Run migrations.",
            "code": "local_registry_not_ready",
        },
        status=503,
    )


def _fhir_unavailable_response() -> Response:
    return Response(
        {
            "detail": "No se pudo contactar el servidor FHIR",
            "code": "fhir_unavailable",
        },
        status=503,
    )


def _is_missing_local_registry_table(error: OperationalError) -> bool:
    return "no such table" in str(error).lower()


def _get_authenticated_subject_from_context(request: HttpRequest) -> str | None:
    user = getattr(request, "user", None)
    user_sub = getattr(user, "sub", None)
    if user_sub:
        return str(user_sub)

    claims = _get_claims_from_request(request) or {}
    if isinstance(claims, dict):
        claim_sub = claims.get("sub")
        if claim_sub:
            return str(claim_sub)

    return None


def _get_authenticated_user_sub(request: HttpRequest) -> str | None:
    """Obtiene el sujeto autenticado real (OIDC sub) desde user/claims ya validados."""
    return _get_authenticated_subject_from_context(request)

# =========================
# FHIR resources imports (robustos)
# =========================

Bundle = None
Patient = None
MedicationStatement = None
FHIRValidationError = Exception  # fallback genérico


def _try_import_fhir_resources() -> Tuple[Any, Any, Any, Type[Exception]]:
    """
    Intenta importar clases FHIR desde:
      1) legacy: fhir.resources.<resource>
      2) versioned: fhir.resources.R4B.<resource>
      3) versioned: fhir.resources.R5.<resource>

    Devuelve: (Bundle, Patient, MedicationStatement, ValidationErrorClass)
    """
    # 1) Legacy
    try:
        from fhir.resources.bundle import Bundle as _Bundle  # type: ignore
        from fhir.resources.patient import Patient as _Patient  # type: ignore
        from fhir.resources.medicationstatement import (  # type: ignore
            MedicationStatement as _MedicationStatement,
        )

        try:
            from fhir.resources.fhirabstractmodel import (  # type: ignore
                FHIRValidationError as _FHIRValidationError,
            )

            _ValErr = _FHIRValidationError
        except Exception:
            # En algunas versiones la validación es pydantic_core.ValidationError
            try:
                from pydantic import ValidationError as _ValErr  # type: ignore
            except Exception:
                _ValErr = Exception

        return _Bundle, _Patient, _MedicationStatement, _ValErr
    except Exception:
        pass

    # 2) R4B
    try:
        from fhir.resources.R4B.bundle import Bundle as _Bundle  # type: ignore
        from fhir.resources.R4B.patient import Patient as _Patient  # type: ignore
        from fhir.resources.R4B.medicationstatement import (  # type: ignore
            MedicationStatement as _MedicationStatement,
        )

        try:
            from fhir.resources.R4B.fhirabstractmodel import (  # type: ignore
                FHIRValidationError as _FHIRValidationError,
            )

            _ValErr = _FHIRValidationError
        except Exception:
            try:
                from pydantic import ValidationError as _ValErr  # type: ignore
            except Exception:
                _ValErr = Exception

        return _Bundle, _Patient, _MedicationStatement, _ValErr
    except Exception:
        pass

    # 3) R5
    try:
        from fhir.resources.R5.bundle import Bundle as _Bundle  # type: ignore
        from fhir.resources.R5.patient import Patient as _Patient  # type: ignore
        from fhir.resources.R5.medicationstatement import (  # type: ignore
            MedicationStatement as _MedicationStatement,
        )

        try:
            from fhir.resources.R5.fhirabstractmodel import (  # type: ignore
                FHIRValidationError as _FHIRValidationError,
            )

            _ValErr = _FHIRValidationError
        except Exception:
            try:
                from pydantic import ValidationError as _ValErr  # type: ignore
            except Exception:
                _ValErr = Exception

        return _Bundle, _Patient, _MedicationStatement, _ValErr
    except Exception:
        pass

    raise ImportError("No se pudo importar fhir.resources (Bundle/Patient/MedicationStatement).")


try:
    Bundle, Patient, MedicationStatement, FHIRValidationError = _try_import_fhir_resources()
except ImportError as exc:  # pragma: no cover
    logger.warning("Dependencia fhir.resources no disponible: %s", exc)
    Bundle = Patient = MedicationStatement = None
    FHIRValidationError = Exception


# =========================
# Content negotiation: FHIR JSON (DRF)
# =========================

class FHIRJSONParser(JSONParser):
    """
    Permite recibir Content-Type: application/fhir+json
    """
    media_type = "application/fhir+json"


class FHIRJSONRenderer(JSONRenderer):
    """
    Permite responder con Accept: application/fhir+json
    """
    media_type = "application/fhir+json"
    format = "fhir+json"


# =========================
# Config
# =========================

FHIR_BASE = os.environ.get("FHIR_BASE") or os.environ.get("FHIR_BASE_URL") or "http://localhost:8080/fhir"
# Default to local minimal validation; strict environments must still declare the mode explicitly at startup.
HANDOVER_FHIR_VALIDATION_MODE = os.getenv("HANDOVER_FHIR_VALIDATION_MODE", "local").lower().strip()
HANDOVER_VALIDATE_STRICT = os.getenv("HANDOVER_VALIDATE_STRICT", "false").lower().strip()
HANDOVER_REQUIRE_RBAC_ON_FHIR = os.getenv("HANDOVER_REQUIRE_RBAC_ON_FHIR", "true").lower().strip()
OIDC_TOKEN_URL = os.getenv("OIDC_TOKEN_URL", "")
OIDC_CLIENT_ID = os.getenv("OIDC_CLIENT_ID", "")
OIDC_CLIENT_SECRET = os.getenv("OIDC_CLIENT_SECRET", "")
OIDC_SCOPE = os.getenv("OIDC_SCOPE", "")
SIGNATURE_SETTINGS: SignatureSettings = load_settings()


def _parse_signature_when(value: str | None) -> datetime.datetime | None:
    if not value:
        return None
    try:
        normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
        return datetime.datetime.fromisoformat(normalized)
    except Exception:
        return None


def _create_audit_event_for_transaction(
    request: HttpRequest,
    *,
    bundle: Dict[str, Any],
    user_id: str | None,
    unit_id: str | None,
) -> bool:
    patient_id = None
    composition = None
    outgoing_attester, incoming_attester = _extract_final_handover_attesters(bundle, user_id=user_id)
    try:
        for e in (bundle.get("entry") or []):
            r = (e or {}).get("resource") or {}
            if r.get("resourceType") == "Patient" and r.get("id"):
                patient_id = r.get("id")
            if r.get("resourceType") == "Composition" and not composition:
                composition = r
    except Exception:
        pass

    def agent_from_attester(attester: dict | None, label: str):
        if not attester:
            return None
        party = attester.get("party") or {}
        who_value = _attester_actor_id(attester)
        if not who_value:
            return None
        display = party.get("display") or who_value
        return {
            "type": {"text": label},
            "who": {"identifier": {"system": "urn:handover:user-id", "value": who_value}, "display": display},
            "requestor": False,
        }

    audit = {
        "resourceType": "AuditEvent",
        "type": {
            "system": "http://terminology.hl7.org/CodeSystem/audit-event-type",
            "code": "rest",
            "display": "RESTful Operation",
        },
        "subtype": [{
            "system": "http://hl7.org/fhir/restful-interaction",
            "code": "transaction",
            "display": "transaction",
        }],
        "action": "C",
        "recorded": timezone.now().astimezone(datetime.timezone.utc).isoformat().replace("+00:00", "Z"),
        "outcome": "0",
        "agent": [{
            "type": {"text": "human/user"},
            "who": {"identifier": {"value": user_id or "anonymous"}},
            "requestor": True,
            "network": {
                "address": request.META.get("REMOTE_ADDR") or "0.0.0.0",
                "type": "2",
            },
            "location": {"identifier": {"value": unit_id or ""}},
        }],
        "source": {"observer": {"identifier": {"value": "handover-api"}}},
    }

    outgoing_agent = agent_from_attester(outgoing_attester, "outgoing-nurse-signature")
    incoming_agent = agent_from_attester(incoming_attester, "incoming-nurse-signature")
    if outgoing_agent:
        audit["agent"].append(outgoing_agent)
    if incoming_agent:
        audit["agent"].append(incoming_agent)

    if patient_id:
        patient_key = build_audit_patient_key(patient_id)
        if patient_key:
            audit["entity"] = [{
                "what": {
                    "identifier": {
                        "system": "urn:handover:audit:patient-key",
                        "value": patient_key,
                    }
                }
            }]

    if composition:
        composition_id = composition.get("id") or "unknown"
        signature_value = (
            ("outgoingSigned" if outgoing_agent else "notSigned")
            + (";incomingSigned" if incoming_agent else ";incomingNotSigned")
        )
        audit["entity"] = (audit.get("entity") or []) + [{
            "what": {"reference": f"Composition/{composition_id}"},
            "detail": [{"type": "signature-status", "valueString": signature_value}],
        }]

    try:
        response = httpx.post(
            f"{FHIR_BASE.rstrip('/')}/AuditEvent",
            json=audit,
            headers=get_fhir_headers(request),
            timeout=30,
        )
        return isinstance(response.status_code, int) and 200 <= response.status_code < 300
    except Exception:
        logger.exception("No se pudo emitir AuditEvent para transacción FHIR")
        return False


def _bundle_signature_list(bundle: Dict[str, Any]) -> list[Dict[str, Any]]:
    signature_node = bundle.get("signature")
    if isinstance(signature_node, dict):
        return [signature_node]
    return [item for item in signature_node if isinstance(item, dict)] if isinstance(signature_node, list) else []


def _bundle_has_clinician_signature(bundle: Dict[str, Any]) -> bool:
    return any(
        classify_bundle_signature(item) == "clinical" and isinstance(item.get("data"), str) and item["data"].strip()
        for item in _bundle_signature_list(bundle)
    )


def _normalize_actor_reference(reference: Any) -> str | None:
    if not isinstance(reference, str):
        return None
    raw = reference.strip()
    if not raw:
        return None
    if "/" in raw:
        raw = raw.rsplit("/", 1)[-1].strip()
    if not raw:
        return None
    normalized = unquote(raw).strip()
    return normalized or None


def _signature_actor_ids(bundle: Dict[str, Any]) -> list[str]:
    actor_ids: list[str] = []
    for signature in _bundle_signature_list(bundle):
        who = signature.get("who") or {}
        if not isinstance(who, dict):
            continue
        actor_id = None
        identifier = who.get("identifier") or {}
        if isinstance(identifier, dict):
            value = identifier.get("value")
            if isinstance(value, str) and value.strip():
                actor_id = value.strip()
        if not actor_id:
            actor_id = _normalize_actor_reference(who.get("reference"))
        if actor_id and actor_id not in actor_ids:
            actor_ids.append(actor_id)
    return actor_ids


def _extract_final_handover_attesters(
    bundle: Dict[str, Any],
    *,
    user_id: str | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    for entry in bundle.get("entry") or []:
        if not isinstance(entry, dict):
            continue
        resource = entry.get("resource")
        if not isinstance(resource, dict):
            continue
        if resource.get("resourceType") != "Composition":
            continue
        if str(resource.get("status") or "").strip().lower() != "final":
            continue
        attesters = resource.get("attester") or []
        if not isinstance(attesters, list):
            return None, None
        candidates = [attester for attester in attesters if isinstance(attester, dict)]

        outgoing = None
        incoming = None
        signature_actor_ids = set(_signature_actor_ids(bundle))

        for attester in candidates:
            actor_id = _attester_actor_id(attester)
            if actor_id and actor_id in signature_actor_ids:
                outgoing = attester
                break

        if user_id:
            for attester in candidates:
                if attester is outgoing:
                    continue
                if _attester_actor_id(attester) == user_id:
                    incoming = attester
                    break

        if not incoming:
            for attester in candidates:
                if attester is outgoing:
                    continue
                if _attester_actor_id(attester):
                    incoming = attester
                    break

        if not outgoing:
            for attester in candidates:
                if attester is incoming:
                    continue
                if _attester_actor_id(attester):
                    outgoing = attester
                    break

        return outgoing, incoming
    return None, None


def _attester_actor_id(attester: Dict[str, Any] | None) -> str | None:
    if not isinstance(attester, dict):
        return None
    party = attester.get("party") or {}
    if not isinstance(party, dict):
        return None
    identifier = party.get("identifier") or {}
    if isinstance(identifier, dict):
        value = identifier.get("value")
        if isinstance(value, str) and value.strip():
            return value.strip()
    return _normalize_actor_reference(party.get("reference"))


def _attester_record(attester: Dict[str, Any] | None) -> Dict[str, str] | None:
    actor_id = _attester_actor_id(attester)
    if not actor_id:
        return None
    party = attester.get("party") or {}
    party_identifier = party.get("identifier") if isinstance(party, dict) else {}
    system = ""
    if isinstance(party_identifier, dict):
        system = str(party_identifier.get("system") or "")
    return {
        "actorId": actor_id,
        "display": str((party or {}).get("display") or actor_id),
        "time": str(attester.get("time") or ""),
        "identifierSystem": system,
    }


def _bundle_has_transport_signature(bundle: Dict[str, Any]) -> bool:
    signature_node = bundle.get("signature")
    return isinstance(signature_node, dict) and classify_bundle_signature(signature_node) == "transport"


def _strip_transport_signature(bundle: Dict[str, Any]) -> None:
    if _bundle_has_transport_signature(bundle):
        bundle.pop("signature", None)


def _bundle_is_final_handover(bundle: Dict[str, Any]) -> bool:
    for entry in bundle.get("entry") or []:
        if not isinstance(entry, dict):
            continue
        resource = entry.get("resource")
        if not isinstance(resource, dict):
            continue
        if resource.get("resourceType") != "Composition":
            continue
        if str(resource.get("status") or "").strip().lower() == "final":
            return True
    return False


def _ensure_bundle_signature(bundle: Dict[str, Any], user_id: str | None, *, original_bundle: Dict[str, Any] | None = None) -> Optional[Response]:
    if _bundle_is_final_handover(bundle):
        outgoing_attester, incoming_attester = _extract_final_handover_attesters(bundle, user_id=user_id)
        outgoing_actor = _attester_actor_id(outgoing_attester)
        incoming_actor = _attester_actor_id(incoming_attester)

        if not _bundle_has_clinician_signature(bundle):
            return Response({"errors": ["Final handover bundle requires outgoing attestation evidence."]}, status=400)
        if not outgoing_actor:
            return Response({"errors": ["Final handover bundle requires an outgoing nurse attestation."]}, status=400)
        if not incoming_actor:
            return Response({"errors": ["Final handover bundle requires an incoming nurse attestation."]}, status=400)
        if outgoing_actor == incoming_actor:
            return Response({"errors": ["Final handover bundle requires distinct outgoing and incoming actors."]}, status=400)
        if user_id and incoming_actor != user_id:
            return Response({"errors": ["Authenticated user must match the incoming handover attestation."]}, status=403)

    if _bundle_has_transport_signature(bundle):
        try:
            verification = verify_bundle_signature(original_bundle or bundle, settings=SIGNATURE_SETTINGS)
        except SignatureVerificationError:
            return Response({"errors": ["Invalid signature"]}, status=400)
        except SignatureOperationError:
            return Response({"errors": ["Signature service unavailable"]}, status=503)
        except Exception:
            return Response({"errors": ["Invalid signature"]}, status=400)

        if verification:
            record_signature_audit(
                user_id=user_id,
                bundle_hash=verification.bundle_hash,
                signature_b64=verification.signature_b64,
                signed_at=_parse_signature_when(
                    bundle.get("signature", {}).get("when") if isinstance(bundle.get("signature"), dict) else None
                ),
            )
            _strip_transport_signature(bundle)
        return None

    if not SIGNATURE_SETTINGS.enabled:
        logger.info("Firma digital de Bundle deshabilitada; se reenvía sin firma/validación criptográfica.")
        return None

    if not user_id:
        logger.warning("Skipping bundle signing because authenticated actor is missing.")
        return Response({"errors": ["Unknown authenticated actor for signature"]}, status=401)

    try:
        signature = sign_bundle(bundle, user_id=user_id, settings=SIGNATURE_SETTINGS)
    except SignatureOperationError:
        return Response({"errors": ["Signature service unavailable"]}, status=503)

    if signature:
        record_signature_audit(
            user_id=user_id,
            bundle_hash=signature.bundle_hash,
            signature_b64=signature.signature_b64,
            signed_at=_parse_signature_when(signature.fhir_signature.get("when")),
        )
    return None


def _emit_handover_closure_attestation_event(
    request: HttpRequest,
    *,
    bundle: Dict[str, Any],
    user_id: str,
    unit_id: str | None,
) -> None:
    if not _bundle_is_final_handover(bundle):
        return

    outgoing_attester, incoming_attester = _extract_final_handover_attesters(bundle, user_id=user_id)
    outgoing_record = _attester_record(outgoing_attester)
    incoming_record = _attester_record(incoming_attester)
    if not outgoing_record or not incoming_record:
        return

    emit_audit_event(
        event_type="handover_closure_attestation",
        action="create",
        status="success",
        http_status=201,
        request=request,
        user_sub=user_id,
        resource_type="Bundle",
        resource_id=_get_bundle_identifier_value(bundle),
        meta={
            "closureAttestation": {
                "outgoing": outgoing_record,
                "incoming": incoming_record,
                "actorsDistinct": outgoing_record["actorId"] != incoming_record["actorId"],
                "unitId": str(unit_id or ""),
                "transportSignaturePresent": _bundle_has_transport_signature(bundle),
                "clinicalSignaturePresent": _bundle_has_clinician_signature(bundle),
            }
        },
    )

def _ensure_secure_url(url: str) -> str:
    if url.startswith("https://"):
        return url
    if url.startswith("http://localhost") or url.startswith("http://127.0.0.1"):
        return url
    if settings.DEBUG or AuthenticatedAPIView._running_tests():
        logger.warning("FHIR_BASE is not HTTPS; configure HTTPS in production.")
        return url
    raise RuntimeError("FHIR_BASE must use HTTPS in production.")


FHIR_BASE = _ensure_secure_url(FHIR_BASE)


def _get_request_bearer_token(request: HttpRequest) -> Optional[str]:
    token = getattr(request, "auth_token", None)
    if isinstance(token, str) and token.strip():
        return token.strip()
    auth_header = request.META.get("HTTP_AUTHORIZATION", "")
    if not auth_header:
        return None
    parts = auth_header.split()
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1]
    return None


def get_fhir_headers(request: HttpRequest) -> Dict[str, str]:
    """
    Headers para hablar con el servidor FHIR aguas abajo.
    Reenvía el access token del usuario para aplicar RBAC en el FHIR server.
    """
    headers = {
        "Content-Type": "application/fhir+json",
        "Accept": "application/fhir+json",
    }

    token = _get_request_bearer_token(request)
    if token:
        headers["Authorization"] = f"Bearer {token}"
        return headers

    # ✅ TESTS: NO exigir token (respx mocks no mandan Authorization)
    if AuthenticatedAPIView._running_tests():
        return headers

    # ✅ PROD/real: si se exige RBAC y no hay token -> 403
    if HANDOVER_REQUIRE_RBAC_ON_FHIR in ("1", "true", "yes", "on"):
        raise PermissionDenied("Missing user access token for FHIR request.")

    return headers


def _ensure_json_object(payload: Any) -> Optional[Response]:
    if not isinstance(payload, dict):
        return Response({"errors": ["Invalid payload."]}, status=400)
    return None


def _validate_minimal_bundle(payload: Dict[str, Any]) -> list[str]:
    errors: list[str] = []
    if payload.get("resourceType") != "Bundle":
        errors.append("Payload no es un Bundle FHIR válido (resourceType != 'Bundle').")
        return errors

    bundle_type = payload.get("type")
    if bundle_type != "transaction":
        errors.append("El Bundle FHIR debe ser de tipo 'transaction'.")

    entries = payload.get("entry")
    if not isinstance(entries, list):
        errors.append("El Bundle FHIR debe incluir 'entry' como lista.")
        return errors

    for entry in entries:
        resource = (entry or {}).get("resource") if isinstance(entry, dict) else None
        if not isinstance(resource, dict) or not isinstance(resource.get("resourceType"), str):
            errors.append("Cada entry debe incluir un resource con resourceType.")
            break

    return errors


def _emit_resource_audit(
    *,
    request: HttpRequest,
    resource_type: str,
    payload_obj: Any,
    status: str,
    http_status: int,
    resource_id: str = "",
    action: str = "create",
    meta: Optional[Dict[str, Any]] = None,
) -> None:
    emit_audit_event(
        event_type="fhir_resource",
        action=action,
        status=status,
        http_status=http_status,
        request=request,
        resource_type=resource_type,
        resource_id=resource_id,
        payload_obj=payload_obj,
        meta=meta,
    )


def _validate_remotely(
    request: HttpRequest, resource: Dict[str, Any], resource_type: str
) -> Optional[Response]:
    if HANDOVER_FHIR_VALIDATION_MODE != "remote":
        return None

    strict_validation = HANDOVER_VALIDATE_STRICT in ("1", "true", "yes", "on") or (
        HANDOVER_VALIDATE_STRICT == "auto" and not settings.DEBUG
    )

    validate_url = f"{FHIR_BASE.rstrip('/')}/{resource_type}/$validate"
    try:
        resp = httpx.post(validate_url, json=resource, headers=get_fhir_headers(request), timeout=30)
    except httpx.HTTPError as exc:
        logger.warning("Error al llamar a $validate para %s (%s): %s", resource_type, validate_url, exc)
        return Response({"errors": ["No se pudo contactar al servidor FHIR (validate)."]}, status=503)

    # Si el server no soporta $validate, seguimos sin bloquear
    if resp.status_code in (404, 405):
        logger.warning("$validate no soportado para %s: %s", resource_type, resp.text)
        if strict_validation:
            return Response(
                {
                    "errors": [
                        (
                            "El servidor FHIR no soporta $validate y "
                            "HANDOVER_VALIDATE_STRICT está habilitado."
                        )
                    ]
                },
                status=503,
            )
        return None

    data = _extract_operation_outcome_payload(resp)
    if data is None:
        try:
            resp.json()
        except Exception:
            logger.warning("Respuesta de validación no es JSON para %s", resource_type)
        return None

    issues = data.get("issue") or []
    if not isinstance(issues, list):
        return None

    has_errors = any(
        isinstance(issue, dict) and issue.get("severity") in ("error", "fatal")
        for issue in issues
    )
    if has_errors:
        return Response(data, status=422)

    return None


def _extract_operation_outcome_payload(response: Any) -> Optional[dict[str, Any]]:
    try:
        data = response.json()
    except Exception:
        return None

    if not isinstance(data, dict):
        return None

    issues = data.get("issue")
    if not isinstance(issues, list):
        return None

    if data.get("resourceType") == "OperationOutcome":
        return data

    return {"resourceType": "OperationOutcome", "issue": issues}


def _post_to_fhir(request: HttpRequest, resource: Dict[str, Any], resource_type: str) -> Response:
    resource = dict(resource)
    if not resource.get("id"):
        resource["id"] = str(uuid.uuid4())

    url = f"{FHIR_BASE.rstrip('/')}/{resource_type}"
    try:
        resp = httpx.post(
            url,
            json=resource,
            headers=get_fhir_headers(request),
            timeout=30,
        )
    except httpx.HTTPError as exc:
        logger.error(
            "Error al enviar %s al servidor FHIR (%s): %s",
            resource_type,
            url,
            exc,
        )
        return Response(
            {"errors": ["No se pudo contactar al servidor FHIR."]},
            status=503,
        )

    if resp.status_code >= 400:
        return Response(
            {"errors": ["FHIR server rejected the request."]},
            status=resp.status_code,
        )

    try:
        return Response(resp.json(), status=resp.status_code)
    except Exception:
        return Response(
            {"errors": ["Respuesta del servidor FHIR no es JSON."]},
            status=502,
        )


def _get_bundle_identifier_value(bundle: Dict[str, Any]) -> str:
    identifier = bundle.get("identifier")
    if isinstance(identifier, dict):
        value = identifier.get("value")
        if value:
            return str(value)
    return ""


def _emit_bundle_audit(
    *,
    request: HttpRequest,
    payload_obj: Any,
    status: str,
    http_status: int,
    resource_id: str,
    meta: Optional[Dict[str, Any]] = None,
    user_sub: str | None = None,
) -> None:
    emit_audit_event(
        event_type="fhir_transaction",
        action="create",
        status=status,
        http_status=http_status,
        request=request,
        resource_type="Bundle",
        resource_id=resource_id,
        payload_obj=payload_obj,
        meta=meta,
        user_sub=user_sub,
    )


# =========================
# Views
# =========================

class CapabilitiesView(APIView):
    """
    Devuelve las capacidades efectivas del usuario autenticado actual.
    Siempre falla cerrado cuando falta o falla el bearer.
    """

    authentication_classes = [Auth0JWTAuthentication]
    permission_classes = [IsAuthenticated]

    def get(self, request):
        claims = _get_claims_from_request(request) or {}
        roles = sorted(extract_roles(claims))
        scopes = sorted(_extract_permissions_from_request(request))
        unit_ids = sorted(_extract_authorized_unit_ids(claims)) if isinstance(claims, dict) else []

        user_sub = ""
        if isinstance(claims, dict):
            user_sub = str(claims.get("sub") or "")
        if not user_sub:
            user = getattr(request, "user", None)
            user_sub = str(getattr(user, "sub", "") or getattr(user, "username", "") or "")

        permissions = {
            "canWriteHandover": "handover:write" in scopes,
            "canReadPatients": "patients:read" in scopes,
            "canCreatePatients": "patients:write" in scopes,
            "canSignHandover": any(r in {"supervisor", "admin"} for r in roles),
            "canViewAudit": ("audit:read" in scopes) or ("handover:audit" in scopes),
            "canSendAuditEvents": ("audit:write" in scopes) or ("handover:write" in scopes),
            "isAdmin": "admin" in roles,
        }

        payload = {
            "userSub": user_sub,
            "roles": roles,
            "scopes": scopes,
            "unitIds": unit_ids,
            "permissions": permissions,
            "scopeCatalog": CLINICAL_SCOPES,
            "fhir": {"version": "R4", "transaction": True, "profiles": FHIR_PROFILES},
            "exceptionHandover": {
                "candidateEnabled": exception_handover_test_enabled() and
                    permissions["canWriteHandover"] and permissions["canReadPatients"] and bool(unit_ids),
                "pilotEnabled": False,
                "reasons": ["C11V_NOT_VERIFIED", "IDP_NOT_VERIFIED", "PROVISIONAL_THRESHOLDS",
                            "STRICT_MODE_NOT_VERIFIED", "INSTITUTIONAL_ENV_NOT_AUTHORIZED"],
            },
        }
        return Response(payload, status=200)

class OAuthRefreshView(APIView):
    """
    Intercambia refresh_token por access_token usando el proveedor OIDC.
    """
    authentication_classes = []
    permission_classes = []

    def post(self, request: HttpRequest) -> Response:
        if not OIDC_TOKEN_URL or not OIDC_CLIENT_ID:
            return Response({"errors": ["OIDC refresh endpoint not configured."]}, status=500)

        payload = request.data if isinstance(request.data, dict) else {}
        refresh_token = payload.get("refresh_token")
        if not refresh_token:
            return Response({"errors": ["Missing refresh_token."]}, status=400)

        form = {
            "grant_type": "refresh_token",
            "client_id": OIDC_CLIENT_ID,
            "refresh_token": refresh_token,
        }
        if OIDC_CLIENT_SECRET:
            form["client_secret"] = OIDC_CLIENT_SECRET
        if OIDC_SCOPE:
            form["scope"] = OIDC_SCOPE

        try:
            resp = httpx.post(
                OIDC_TOKEN_URL,
                data=form,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                timeout=15,
            )
        except httpx.HTTPError as exc:
            logger.error("OIDC refresh failed: %s", exc)
            return Response({"errors": ["OIDC refresh failed."]}, status=502)

        if resp.status_code >= 400:
            return Response({"errors": ["OIDC refresh rejected."]}, status=resp.status_code)

        try:
            data = resp.json()
        except Exception:
            return Response({"errors": ["OIDC refresh response invalid."]}, status=502)

        return Response(
            {
                "access_token": data.get("access_token"),
                "refresh_token": data.get("refresh_token"),
                "expires_in": data.get("expires_in"),
                "token_type": data.get("token_type"),
            },
            status=200,
        )




class HandoverTimingMetricsView(AuthenticatedAPIView):
    _allowed_sections = {"sbar", "vitals", "diagnostics", "treatments"}
    _allowed_keys = {"sectionId", "durationMs", "unitId", "requestId"}
    _forbidden_keys = {
        "payload",
        "patient",
        "sbar",
        "note",
        "text",
        "diagnosis",
        "diagnostics",
        "treatment",
        "treatments",
        "clinical",
    }

    def get_permissions(self):
        if self.request.method == "GET":
            permissions = [
                IsAuthenticated(),
                IsAdminOrSupervisor(),
                HasAnyScope.required("audit:read", "handover:audit")(),
            ]
        else:
            permissions = [
                IsAuthenticated(),
                HasAnyRole.required("nurse", "supervisor", "admin")(),
                HasAnyScope.required("handover:write", "audit:write")(),
            ]
        return permissions

    def _validate_post_payload(self, payload: Any) -> tuple[Optional[dict], Optional[Response]]:
        if not isinstance(payload, dict):
            return None, Response({"errors": ["Invalid payload"]}, status=400)

        keys = set(payload.keys())
        extra = keys - self._allowed_keys
        if extra:
            return None, Response({"errors": ["Invalid fields in payload"]}, status=400)

        forbidden = [key for key in keys if key.lower() in self._forbidden_keys]
        if forbidden:
            return None, Response({"errors": ["Forbidden fields in payload"]}, status=400)

        section_id = str(payload.get("sectionId") or "").strip().lower()
        if section_id not in self._allowed_sections:
            return None, Response({"errors": ["Invalid sectionId"]}, status=400)

        duration_raw = payload.get("durationMs")
        try:
            duration_ms = int(duration_raw)
        except (TypeError, ValueError):
            return None, Response({"errors": ["Invalid durationMs"]}, status=400)

        if duration_ms <= 0 or duration_ms > 60 * 60 * 1000:
            return None, Response({"errors": ["Invalid durationMs"]}, status=400)

        unit_id = str(payload.get("unitId") or "").strip()
        request_id = str(payload.get("requestId") or "").strip()

        if unit_id and len(unit_id) > 255:
            return None, Response({"errors": ["Invalid unitId"]}, status=400)
        if request_id and len(request_id) > 255:
            return None, Response({"errors": ["Invalid requestId"]}, status=400)

        return {
            "sectionId": section_id,
            "durationMs": duration_ms,
            "unitId": unit_id,
            "requestId": request_id,
        }, None

    def post(self, request: HttpRequest) -> Response:
        validated, error_response = self._validate_post_payload(request.data)
        if error_response is not None:
            return error_response

        user_sub = _get_authenticated_user_sub(request)
        if not user_sub:
            return Response({"errors": ["Unauthorized"]}, status=401)

        section_id = str(validated.get("sectionId"))
        duration_ms = int(validated.get("durationMs"))
        unit_id = str(validated.get("unitId") or "")
        request_id = str(validated.get("requestId") or "")

        _authorized_unit_ids, scope_error = _resolve_unit_scope(
            request,
            requested_unit=unit_id or None,
            scope_unavailable_detail="Timing metrics scope could not be resolved for this token.",
            scope_unavailable_code="handover_timing_unit_scope_unavailable",
            forbidden_detail="Requested unit is outside your authorized scope.",
            forbidden_code="handover_timing_forbidden_unit",
            required_unit_detail="unitId is required for this token scope.",
            required_unit_code="handover_timing_unit_filter_required",
        )
        if scope_error is not None:
            return scope_error

        emit_audit_event(
            event_type="handover_timing",
            action="create",
            status="success",
            http_status=201,
            request=request,
            user_sub=user_sub,
            resource_type="AuditEvent",
            resource_id=request_id or section_id,
            request_id=request_id or getattr(request, "audit_request_id", ""),
            meta={
                "fhir": {
                    "resourceType": "AuditEvent",
                    "type": {"code": "handover-timing"},
                    "entity": [
                        {
                            "detail": [
                                {"type": "sectionId", "valueString": section_id},
                                {
                                    "type": "durationMs",
                                    "valueQuantity": {
                                        "value": duration_ms,
                                        "unit": "ms",
                                        "system": "http://unitsofmeasure.org",
                                        "code": "ms",
                                    },
                                },
                                {"type": "unitId", "valueString": unit_id},
                                {"type": "requestId", "valueString": request_id},
                            ]
                        }
                    ],
                },
                "timing": {
                    "sectionId": section_id,
                    "durationMs": duration_ms,
                    "unitId": unit_id,
                    "requestId": request_id,
                },
            },
        )

        return Response({"status": "ok"}, status=201)

    def get(self, request: HttpRequest) -> Response:
        unit_filter = str(request.query_params.get("unitId") or "").strip()
        authorized_unit_ids, scope_error = _resolve_unit_scope(
            request,
            requested_unit=unit_filter or None,
            scope_unavailable_detail="Timing metrics scope could not be resolved for this token.",
            scope_unavailable_code="handover_timing_unit_scope_unavailable",
            forbidden_detail="Requested unit is outside your authorized scope.",
            forbidden_code="handover_timing_forbidden_unit",
        )
        if scope_error is not None:
            return scope_error

        rows = []
        queryset = AuditEvent.objects.filter(event_type="handover_timing")

        if connection.vendor == "postgresql":
            timing_path = KeyTextTransform("timing", "meta")
            queryset = queryset.annotate(
                timing_unit_id_raw=KeyTextTransform("unitId", timing_path),
                timing_section_id_raw=KeyTextTransform("sectionId", timing_path),
                timing_duration_ms_raw=KeyTextTransform("durationMs", timing_path),
            )

            if unit_filter:
                queryset = queryset.filter(timing_unit_id_raw=unit_filter)
            elif authorized_unit_ids is not None:
                queryset = queryset.filter(timing_unit_id_raw__in=sorted(authorized_unit_ids))

            aggregates = (
                queryset.filter(timing_duration_ms_raw__regex=r"^\s*\d+(?:\.\d+)?\s*$")
                .annotate(
                    timing_unit_id=Cast("timing_unit_id_raw", output_field=CharField()),
                    timing_section_id=Lower(Cast("timing_section_id_raw", output_field=CharField())),
                    timing_duration_ms=Cast("timing_duration_ms_raw", output_field=FloatField()),
                )
                .values("timing_unit_id", "timing_section_id")
                .annotate(
                    total_duration_ms=Sum("timing_duration_ms"),
                    samples=Count("id"),
                )
            )

            grouped: dict[tuple[str, str], dict[str, float | int]] = {}
            for aggregate in aggregates:
                section_id = self._normalize_section_id(aggregate.get("timing_section_id"))
                if section_id not in self._allowed_sections:
                    continue

                duration_ms = self._parse_duration_ms(aggregate.get("total_duration_ms"))
                samples = int(aggregate.get("samples") or 0)
                if duration_ms is None or samples <= 0:
                    continue

                unit_id = str(aggregate.get("timing_unit_id") or "").strip() or "unknown"
                key = (unit_id, section_id)
                if key not in grouped:
                    grouped[key] = {"total": 0.0, "samples": 0}

                grouped[key]["total"] += duration_ms
                grouped[key]["samples"] += samples

            for (unit_id, section_id), stats in grouped.items():
                samples = int(stats["samples"])
                if samples <= 0:
                    continue

                avg_duration_ms = float(stats["total"]) / samples
                rows.append({
                    "unitId": unit_id,
                    "sectionId": section_id,
                    "avgDurationMs": round(avg_duration_ms, 2),
                    "samples": samples,
                })
        else:
            grouped: dict[tuple[str, str], dict[str, float | int]] = {}
            for meta in queryset.values_list("meta", flat=True):
                timing = meta.get("timing") if isinstance(meta, dict) else None
                if not isinstance(timing, dict):
                    continue

                timing_unit_id_raw = timing.get("unitId")
                timing_section_id_raw = timing.get("sectionId")
                timing_duration_ms_raw = timing.get("durationMs")

                if unit_filter and str(timing_unit_id_raw or "").strip() != unit_filter:
                    continue
                if authorized_unit_ids is not None and str(timing_unit_id_raw or "").strip() not in authorized_unit_ids:
                    continue

                section_id = self._normalize_section_id(timing_section_id_raw)
                if section_id not in self._allowed_sections:
                    continue

                duration_ms = self._parse_duration_ms(timing_duration_ms_raw)
                if duration_ms is None:
                    continue

                unit_id = str(timing_unit_id_raw or "").strip() or "unknown"
                key = (unit_id, section_id)
                if key not in grouped:
                    grouped[key] = {"total": 0.0, "samples": 0}

                grouped[key]["total"] += duration_ms
                grouped[key]["samples"] += 1

            for (unit_id, section_id), stats in grouped.items():
                samples = int(stats["samples"])
                if samples <= 0:
                    continue

                avg_duration_ms = float(stats["total"]) / samples
                rows.append({
                    "unitId": unit_id,
                    "sectionId": section_id,
                    "avgDurationMs": round(avg_duration_ms, 2),
                    "samples": samples,
                })

        rows.sort(key=lambda item: (item["unitId"], item["sectionId"]))
        return Response({"results": rows}, status=200)

    @staticmethod
    def _normalize_section_id(value: Any) -> str:
        section_id = str(value or "").strip().lower()
        max_passes = 5

        for _ in range(max_passes):
            previous = section_id
            section_id = section_id.strip()

            if len(section_id) >= 2 and section_id[0] == '"' and section_id[-1] == '"':
                section_id = section_id[1:-1].strip()
                continue

            if section_id.startswith('\\"') and section_id.endswith('\\"') and len(section_id) >= 4:
                section_id = section_id[2:-2].strip()
                continue

            if section_id == previous:
                break

        return section_id

    @staticmethod
    def _parse_duration_ms(value: Any) -> Optional[float]:
        if value is None:
            return None

        raw = str(value).strip()
        if not raw:
            return None

        try:
            duration_ms = float(raw)
        except (TypeError, ValueError):
            return None

        if not math.isfinite(duration_ms):
            return None
        if duration_ms < 0:
            return None

        return duration_ms

class DashboardView(AuthenticatedAPIView):
    """Dashboard restringido por rol (admin/supervisor)."""

    permission_classes = [IsAuthenticated, IsAdminOrSupervisor]

    def get_permissions(self):
        return [permission() for permission in self.permission_classes]

    def get(self, request: HttpRequest) -> Response:
        claims = _get_claims_from_request(request) or {}
        roles = sorted(extract_roles(claims))
        return Response(
            {
                "ok": True,
                "message": "Dashboard access granted",
                "roles": roles,
            },
            status=200,
        )

class PatientView(AuthenticatedAPIView):
    def get_permissions(self):
        if self.request.method == "GET":
            permissions = [
                IsAuthenticated(),
                HasAnyRole.required("viewer", "nurse", "supervisor", "admin")(),
                HasAnyScope.required("patients:read")(),
            ]
        else:
            permissions = [
                IsAuthenticated(),
                HasAnyRole.required("nurse", "supervisor", "admin")(),
                HasAnyScope.required("patients:write")(),
            ]
        return permissions

    def get(self, request: HttpRequest) -> Response:
        if Patient is None:
            return Response({"errors": ["Dependencia fhir.resources no disponible."]}, status=500)

        params = dict(request.query_params.items())
        patient_id = params.pop("id", None) or params.pop("patientId", None)
        requested_unit = str(params.get("unit") or params.get("unitId") or "").strip() or None
        authorized_unit_ids, scope_error = _resolve_patient_unit_scope(
            request,
            requested_unit=requested_unit,
        )
        if scope_error is not None:
            return scope_error

        if patient_id and (patient_id in {".", ".."} or any(char in patient_id for char in "/\\%")):
            return Response({"errors": ["Invalid Patient id."]}, status=400)

        if requested_unit:
            params["unit"] = requested_unit
            params.pop("unitId", None)
        elif authorized_unit_ids is not None and not patient_id:
            if len(authorized_unit_ids) == 1:
                params["unit"] = next(iter(authorized_unit_ids))
                params.pop("unitId", None)
            else:
                return _unit_scope_error_response(
                    detail="Explicit unit is required for multi-unit FHIR patient lookups.",
                    code="patients_unit_filter_required",
                )

        base_url = f"{FHIR_BASE.rstrip('/')}/Patient"
        url = f"{base_url}/{quote(patient_id, safe='')}" if patient_id else base_url

        try:
            resp = httpx.get(url, params=params, headers=get_fhir_headers(request), timeout=30)
        except httpx.HTTPError:
            logger.warning("FHIR Patient read unavailable")
            return _fhir_unavailable_response()

        if resp.status_code >= 400:
            return Response({"errors": ["FHIR server rejected the request."]}, status=resp.status_code)

        try:
            payload = resp.json()
        except Exception:
            return Response({"errors": ["Respuesta del servidor FHIR no es JSON."]}, status=502)

        expected_type = "Patient" if patient_id else "Bundle"
        if not isinstance(payload, dict) or payload.get("resourceType") != expected_type:
            return Response({"errors": ["Unexpected FHIR resource type."]}, status=502)

        if authorized_unit_ids is not None:
            if patient_id:
                patient_unit_ids = _extract_patient_resource_unit_ids(payload)
                if not patient_unit_ids:
                    return _unit_scope_error_response(
                        detail="Patient unit could not be resolved for this lookup.",
                        code="patients_unit_scope_unavailable",
                    )
                if len(patient_unit_ids) != 1 or not patient_unit_ids.issubset(authorized_unit_ids):
                    return _unit_scope_error_response(
                        detail="Requested patient is outside your authorized scope.",
                        code="patients_forbidden_unit",
                    )
            else:
                payload = _filter_patient_bundle_to_authorized_units(
                    payload,
                    authorized_unit_ids=authorized_unit_ids,
                )

        return Response(payload, status=resp.status_code)

    def post(self, request: HttpRequest) -> Response:
        if Patient is None:
            return Response({"errors": ["Dependencia fhir.resources no disponible."]}, status=500)

        payload_obj = request.data
        invalid_payload = _ensure_json_object(payload_obj)
        if invalid_payload:
            _emit_resource_audit(
                request=request,
                resource_type="Patient",
                payload_obj=payload_obj,
                status="fail",
                http_status=400,
                meta={"errorCode": "INVALID_PAYLOAD"},
            )
            return invalid_payload

        try:
            patient_obj = Patient.parse_obj(payload_obj)
        except Exception:
            _emit_resource_audit(
                request=request,
                resource_type="Patient",
                payload_obj=payload_obj,
                status="fail",
                http_status=422,
                meta={"errorCode": "FHIR_VALIDATION_ERROR"},
            )
            return Response({"errors": ["Invalid Patient payload."]}, status=422)

        patient = patient_obj.dict(exclude_none=True)
        requested_unit = str(request.query_params.get("unit") or request.query_params.get("unitId") or "").strip() or None
        authorized_unit_ids, scope_error = _resolve_patient_unit_scope(request, requested_unit=requested_unit)
        if scope_error is not None:
            return scope_error
        if authorized_unit_ids is not None:
            patient_unit_ids = _extract_patient_resource_unit_ids(patient)
            if not patient_unit_ids:
                return _unit_scope_error_response(
                    detail="Patient unit could not be resolved for this write.",
                    code="patients_unit_scope_unavailable",
                )
            if len(patient_unit_ids) != 1 or not patient_unit_ids.issubset(authorized_unit_ids):
                return _unit_scope_error_response(
                    detail="Requested patient is outside your authorized scope.",
                    code="patients_forbidden_unit",
                )
        validation_response = _validate_remotely(request, patient, "Patient")
        if validation_response:
            _emit_resource_audit(
                request=request,
                resource_type="Patient",
                payload_obj=patient,
                status="fail",
                http_status=validation_response.status_code,
                meta={"errorCode": "FHIR_VALIDATION_ERROR"},
            )
            return validation_response

        response = _post_to_fhir(request, patient, "Patient")
        status_label = "success" if response.status_code < 400 else "fail"
        _emit_resource_audit(
            request=request,
            resource_type="Patient",
            payload_obj=patient,
            status=status_label,
            http_status=response.status_code,
            resource_id=str(patient.get("id") or ""),
        )
        return response


class PatientsView(AuthenticatedAPIView):
    """Local Patient registry endpoint (non-FHIR)."""

    def get_permissions(self):
        if self.request.method == "GET":
            return [
                IsAuthenticated(),
                HasAnyRole.required("viewer", "nurse", "supervisor", "admin")(),
                HasAnyScope.required("patients:read")(),
            ]
        if self.request.method == "POST":
            return [
                IsAuthenticated(),
                HasAnyRole.required("nurse", "supervisor", "admin")(),
                HasAnyScope.required("patients:write")(),
            ]
        return [IsAuthenticated()]

    @staticmethod
    def _serialize_patient(patient: LocalPatient) -> dict:
        return {
            "id": patient.id,
            "first_name": patient.first_name,
            "last_name": patient.last_name,
            "identifier": patient.identifier,
            "unit": patient.unit,
            "service": patient.service,
            "room": patient.room,
            "active": patient.active,
            "external_fhir_id": patient.external_fhir_id,
            "external_reference": patient.external_reference,
            "fhir_sync_enabled": patient.fhir_sync_enabled,
            "synced_to_fhir": patient.synced_to_fhir,
            "last_fhir_sync_at": patient.last_fhir_sync_at.isoformat() if patient.last_fhir_sync_at else None,
            "fhir_sync_error": patient.fhir_sync_error,
        }

    @staticmethod
    def _validate_payload(payload: object) -> tuple[dict, dict[str, list[str]]]:
        errors: dict[str, list[str]] = {}
        if not isinstance(payload, dict):
            return {}, {"non_field_errors": ["Body must be a JSON object."]}

        required_fields = ["first_name", "last_name", "identifier", "unit", "service", "room"]
        cleaned: dict[str, object] = {}

        for field in required_fields:
            value = payload.get(field)
            if not isinstance(value, str) or not value.strip():
                errors[field] = ["This field is required."]
            else:
                cleaned[field] = value.strip()

        active = payload.get("active", True)
        if not isinstance(active, bool):
            errors["active"] = ["Must be a boolean."]
        else:
            cleaned["active"] = active

        external_fhir_id = payload.get("external_fhir_id")
        if external_fhir_id is not None and not isinstance(external_fhir_id, str):
            errors["external_fhir_id"] = ["Must be a string."]
        else:
            cleaned["external_fhir_id"] = external_fhir_id.strip() if isinstance(external_fhir_id, str) else None

        external_reference = payload.get("external_reference")
        if external_reference is not None and not isinstance(external_reference, str):
            errors["external_reference"] = ["Must be a string."]
        else:
            cleaned["external_reference"] = external_reference.strip() if isinstance(external_reference, str) else None

        fhir_sync_enabled = payload.get("fhir_sync_enabled")
        if fhir_sync_enabled is not None and not isinstance(fhir_sync_enabled, bool):
            errors["fhir_sync_enabled"] = ["Must be a boolean."]
        else:
            cleaned["fhir_sync_enabled"] = fhir_sync_enabled

        return cleaned, errors

    def get(self, request: HttpRequest) -> Response:
        requested_unit = str(
            request.query_params.get("unit") or request.query_params.get("unitId") or ""
        ).strip() or None
        authorized_unit_ids, scope_error = _resolve_patient_unit_scope(
            request,
            requested_unit=requested_unit,
        )
        if scope_error is not None:
            return scope_error

        # 1) Prefer local patients if present (pilot autonomous mode)
        try:
            queryset = LocalPatient.objects.all()
            if requested_unit:
                queryset = queryset.filter(unit=requested_unit)
            elif authorized_unit_ids is not None:
                queryset = queryset.filter(unit__in=sorted(authorized_unit_ids))

            if queryset.exists():
                entries = [{"resource": self._serialize_patient(p)} for p in queryset]
                return Response(
                    {
                        "resourceType": "Bundle",
                        "type": "searchset",
                        "total": len(entries),
                        "entry": entries,
                    },
                    status=200,
                )
        except OperationalError as exc:
            if _is_missing_local_registry_table(exc):
                return _local_registry_not_ready_response()
            raise

        # 2) If no local patients yet, try remote FHIR (legacy behavior)
        url = f"{FHIR_BASE.rstrip('/')}/Patient"
        params = dict(request.query_params.items())
        if requested_unit:
            params["unit"] = requested_unit
            params.pop("unitId", None)
        elif authorized_unit_ids is not None:
            if len(authorized_unit_ids) == 1:
                params["unit"] = next(iter(authorized_unit_ids))
                params.pop("unitId", None)
            else:
                remote_bundles: list[dict[str, Any]] = []
                for unit_id in sorted(authorized_unit_ids):
                    unit_params = dict(params)
                    unit_params["unit"] = unit_id
                    unit_params.pop("unitId", None)
                    try:
                        resp = httpx.get(
                            url,
                            params=unit_params,
                            headers=get_fhir_headers(request),
                            timeout=30,
                        )
                    except httpx.HTTPError:
                        logger.warning("FHIR Patient search unavailable during multi-unit lookup")
                        return _fhir_unavailable_response()

                    if resp.status_code >= 400:
                        return Response(
                            {"errors": ["FHIR server rejected the request."]},
                            status=resp.status_code,
                        )

                    try:
                        remote_bundle = resp.json()
                    except Exception:
                        return Response({"errors": ["FHIR server response is not JSON."]}, status=502)
                    if not isinstance(remote_bundle, dict) or remote_bundle.get("resourceType") != "Bundle":
                        return Response({"errors": ["Unexpected FHIR resource type."]}, status=502)
                    remote_bundles.append(remote_bundle)

                return Response(
                    _filter_patient_bundle_to_authorized_units(
                        _merge_patient_search_bundles(remote_bundles),
                        authorized_unit_ids=authorized_unit_ids,
                    ),
                    status=200,
                )
        try:
            resp = httpx.get(url, params=params, headers=get_fhir_headers(request), timeout=30)
        except httpx.HTTPError:
            logger.warning("FHIR Patient search unavailable")
            return _fhir_unavailable_response()

        if resp.status_code >= 400:
            return Response({"errors": ["FHIR server rejected the request."]}, status=resp.status_code)

        try:
            payload = resp.json()
        except Exception:
            return Response({"errors": ["FHIR server response is not JSON."]}, status=502)
        if not isinstance(payload, dict) or payload.get("resourceType") != "Bundle":
            return Response({"errors": ["Unexpected FHIR resource type."]}, status=502)

        return Response(
            _filter_patient_bundle_to_authorized_units(
                payload,
                authorized_unit_ids=authorized_unit_ids,
            ),
            status=resp.status_code,
        )

    def post(self, request: HttpRequest) -> Response:
        payload, errors = self._validate_payload(request.data)
        if errors:
            return Response({"errors": errors}, status=400)

        requested_unit = str(payload.get("unit") or "").strip() or None
        _, scope_error = _resolve_patient_unit_scope(
            request,
            requested_unit=requested_unit,
        )
        if scope_error is not None:
            return scope_error

        try:
            patient = LocalPatient.objects.create(**payload)
        except IntegrityError:
            return Response(
                {"errors": {"identifier": ["Identifier already exists for this unit."]}},
                status=400,
            )
        except OperationalError as exc:
            if _is_missing_local_registry_table(exc):
                return _local_registry_not_ready_response()
            raise

        return Response(self._serialize_patient(patient), status=201)


class MedicationStatementView(AuthenticatedAPIView):
    permission_classes = [
        IsAuthenticated,
        HasAnyRole.required("nurse", "supervisor", "admin"),
        HasAllScopes.required("fhir:transaction", "handover:write"),
    ]

    def get_permissions(self):
        return [permission() for permission in self.permission_classes]

    def post(self, request: HttpRequest) -> Response:
        if MedicationStatement is None:
            return Response({"errors": ["Dependencia fhir.resources no disponible."]}, status=500)

        payload_obj = request.data
        invalid_payload = _ensure_json_object(payload_obj)
        if invalid_payload:
            _emit_resource_audit(
                request=request,
                resource_type="MedicationStatement",
                payload_obj=payload_obj,
                status="fail",
                http_status=400,
                meta={"errorCode": "INVALID_PAYLOAD"},
            )
            return invalid_payload

        try:
            ms_obj = MedicationStatement.parse_obj(payload_obj)
        except Exception:
            _emit_resource_audit(
                request=request,
                resource_type="MedicationStatement",
                payload_obj=payload_obj,
                status="fail",
                http_status=422,
                meta={"errorCode": "FHIR_VALIDATION_ERROR"},
            )
            return Response({"errors": ["Invalid MedicationStatement payload."]}, status=422)

        medication_statement = ms_obj.dict(exclude_none=True)
        validation_response = _validate_remotely(request, medication_statement, "MedicationStatement")
        if validation_response:
            _emit_resource_audit(
                request=request,
                resource_type="MedicationStatement",
                payload_obj=medication_statement,
                status="fail",
                http_status=validation_response.status_code,
                meta={"errorCode": "FHIR_VALIDATION_ERROR"},
            )
            return validation_response

        response = _post_to_fhir(request, medication_statement, "MedicationStatement")
        status_label = "success" if response.status_code < 400 else "fail"
        _emit_resource_audit(
            request=request,
            resource_type="MedicationStatement",
            payload_obj=medication_statement,
            status=status_label,
            http_status=response.status_code,
            resource_id=str(medication_statement.get("id") or ""),
        )
        return response


class BundleView(AuthenticatedAPIView):
    authentication_classes = [Auth0JWTAuthentication]
    permission_classes = [
        IsAuthenticated,
        HasAnyRole.required(*FHIR_TRANSACTION_ALLOWED_ROLES),
        HasAllScopes.required(*FHIR_TRANSACTION_REQUIRED_SCOPES),
    ]

    def get_permissions(self):
        return [permission() for permission in self.permission_classes]

    def get_authenticators(self):
        classes = [authenticator for authenticator in self.authentication_classes if authenticator is not None]
        return [authenticator() for authenticator in classes]

    def post(self, request: HttpRequest) -> Response:
        if Bundle is None:
            return Response(
                {"errors": ["Dependencia fhir.resources no disponible."], "code": "FHIR_DEPENDENCY"},
                status=500,
            )

        user_id = _get_authenticated_user_sub(request)

        if user_id is None:
            return Response({"detail": "Invalid token: missing subject"}, status=401)

        payload_obj = request.data
        invalid_payload = _ensure_json_object(payload_obj)
        if invalid_payload:
            _emit_bundle_audit(
                request=request,
                payload_obj=payload_obj,
                status="fail",
                http_status=400,
                resource_id=getattr(request, "audit_request_id", ""),
                meta={"errorCode": "INVALID_PAYLOAD"},
            )
            return Response({"errors": ["Invalid Bundle payload."], "code": "INVALID_BUNDLE"}, status=400)

        # ✅ Validación mínima (siempre). Permite Bundles “mínimos” de tests.
        minimal_errors = _validate_minimal_bundle(payload_obj)
        if minimal_errors:
            _emit_bundle_audit(
                request=request,
                payload_obj=payload_obj,
                status="fail",
                http_status=422,
                resource_id=getattr(request, "audit_request_id", ""),
                meta={"errorCode": "FHIR_VALIDATION_ERROR"},
            )
            return Response({"errors": minimal_errors, "code": "INVALID_BUNDLE"}, status=422)

        def reject_signature(message: str) -> Response:
            _emit_bundle_audit(
                request=request,
                payload_obj=payload_obj,
                status="fail",
                http_status=400,
                resource_id=_get_bundle_identifier_value(payload_obj) or getattr(request, "audit_request_id", ""),
                meta={"errorCode": "SIGNATURE_ERROR"},
            )
            return Response({"errors": [message]}, status=400)

        signature_node = payload_obj.get("signature")
        if isinstance(signature_node, list):
            if len(signature_node) != 1:
                return reject_signature("Ambiguous Bundle.signature")
            signature_node = signature_node[0]
            if not isinstance(signature_node, dict):
                return reject_signature("Invalid Bundle.signature")
        try:
            if classify_bundle_signature(signature_node) == "transport" and isinstance(payload_obj.get("signature"), list):
                return reject_signature("Ambiguous Bundle.signature")
        except SignatureVerificationError:
            return reject_signature("Invalid Bundle.signature")
        normalized_payload = copy.deepcopy(payload_obj)
        if isinstance(normalized_payload.get("signature"), list):
            normalized_payload["signature"] = normalized_payload["signature"][0]

        # ✅ Validación strict SOLO si está activado.
        if HANDOVER_FHIR_VALIDATION_MODE == "strict":
            try:
                bundle_obj = Bundle.model_validate(normalized_payload)  # Pydantic v2
                bundle = bundle_obj.model_dump(exclude_none=True)
            except Exception:
                _emit_bundle_audit(
                    request=request,
                    payload_obj=payload_obj,
                    status="fail",
                    http_status=422,
                    resource_id=getattr(request, "audit_request_id", ""),
                    meta={"errorCode": "FHIR_VALIDATION_ERROR"},
                )
                return Response(
                    {"errors": ["FHIR schema validation failed"], "code": "INVALID_BUNDLE"},
                    status=422,
                )
        else:
            # no strict: usar payload tal cual (ya pasó validación mínima)
            bundle = normalized_payload

        signature_error = _ensure_bundle_signature(bundle, user_id, original_bundle=payload_obj)
        if signature_error:
            _emit_bundle_audit(
                request=request,
                payload_obj=bundle,
                status="fail",
                http_status=signature_error.status_code,
                resource_id=_get_bundle_identifier_value(bundle) or getattr(request, "audit_request_id", ""),
                meta={"errorCode": "SIGNATURE_ERROR"},
            )
            return signature_error

        payload_hash = hashlib.sha256(canonical_json(bundle)).hexdigest()

        resolved_unit_id, unit_scope_error = _resolve_fhir_transaction_unit_scope(
            request,
            bundle=bundle,
        )
        if unit_scope_error is not None:
            unit_scope_code = ""
            if isinstance(getattr(unit_scope_error, "data", None), dict):
                unit_scope_code = str(unit_scope_error.data.get("code") or "").strip()
            _emit_bundle_audit(
                request=request,
                payload_obj=bundle,
                status="fail",
                http_status=unit_scope_error.status_code,
                resource_id=_get_bundle_identifier_value(bundle) or getattr(request, "audit_request_id", ""),
                meta={
                    "errorCode": "UNIT_SCOPE_ERROR",
                    "unitScopeCode": unit_scope_code or None,
                },
            )
            return unit_scope_error

        request.META["HTTP_X_UNIT_ID"] = resolved_unit_id

        # Tag de tracking
        bundle_meta = bundle.get("meta") or {}
        tags = bundle_meta.get("tag") or []
        tags = tags if isinstance(tags, list) else []
        tags.append({"system": "urn:handover:tx", "code": str(uuid.uuid4())})
        bundle_meta["tag"] = tags
        bundle["meta"] = bundle_meta

        try:
            prior_intent = has_transaction_intent(bundle=bundle, request=request)
        except DatabaseError:
            return Response({'code': 'transaction_intent_unavailable'}, status=503)
        validation_response = None if prior_intent else _validate_remotely(request, bundle, "Bundle")
        if validation_response:
            _emit_bundle_audit(
                request=request,
                payload_obj=bundle,
                status="fail",
                http_status=validation_response.status_code,
                resource_id=_get_bundle_identifier_value(bundle) or getattr(request, "audit_request_id", ""),
                meta={"errorCode": "FHIR_VALIDATION_ERROR"},
            )
            return validation_response

        headers = get_fhir_headers(request)
        headers["Prefer"] = "return=representation"

        try:
            record, created = claim_transaction_intent(
                bundle=bundle, request=request, unit_id=resolved_unit_id, payload_hash=payload_hash,
                actor_sub=user_id,
            )
        except TransactionIntentConflict:
            _emit_bundle_audit(
                request=request, payload_obj=bundle, status='fail', http_status=409,
                resource_id=_get_bundle_identifier_value(bundle) or getattr(request, 'audit_request_id', ''),
                meta={'errorCode': 'IDEMPOTENCY_CONFLICT'},
            )
            return Response({'code': 'idempotency_conflict', 'detail': 'Transaction key conflicts with prior content.'}, status=409)
        except DatabaseError:
            return Response({'code': 'transaction_intent_unavailable'}, status=503)

        if not created:
            if record.status in (HandoverBundleRecord.STATUS_PENDING, HandoverBundleRecord.STATUS_UNKNOWN):
                reconciled = _reconcile_transaction_record(record, request)
                if reconciled is None:
                    return _transaction_unknown_response()
                try:
                    recovered = transition_transaction_intent(
                        record, status=HandoverBundleRecord.STATUS_SUCCEEDED,
                        response=reconciled, response_status=200,
                    )
                except DatabaseError:
                    return _transaction_unknown_response()
                if recovered:
                    stored_bundle = _resolve_persisted_handover_bundle(record)
                    _complete_transaction_side_effects(
                        request, record=record, bundle=stored_bundle,
                        user_id=record.accepted_actor_sub, unit_id=resolved_unit_id,
                    )
                return Response(reconciled, status=200)
            if record.response_json is None or record.response_status is None:
                return Response({'code': 'transaction_result_unavailable'}, status=503)
            try:
                cached_response = decrypt_bundle_document(
                    record.response_json, encryption_metadata=record.encryption_metadata,
                )
            except ClinicalBundleStorageError:
                return Response({'code': 'transaction_result_unavailable'}, status=503)
            if record.status == HandoverBundleRecord.STATUS_SUCCEEDED and record.effects_pending:
                try:
                    stored_bundle = _resolve_persisted_handover_bundle(record)
                    _complete_transaction_side_effects(
                        request, record=record, bundle=stored_bundle,
                        user_id=record.accepted_actor_sub, unit_id=resolved_unit_id,
                    )
                except ClinicalBundleStorageError:
                    logger.warning('Confirmed transaction effects cannot recover without retained bundle')
            _emit_bundle_audit(
                request=request, payload_obj=bundle,
                status='success' if record.status == HandoverBundleRecord.STATUS_SUCCEEDED else 'fail',
                http_status=record.response_status,
                resource_id=_get_bundle_identifier_value(bundle), meta={'errorCode': 'TRANSACTION_REPLAY'},
            )
            return Response(cached_response, status=record.response_status)

        try:
            ready_to_send = transition_transaction_intent(record, status=HandoverBundleRecord.STATUS_UNKNOWN)
        except DatabaseError:
            return Response({'code': 'transaction_intent_unavailable'}, status=503)
        if not ready_to_send:
            return _transaction_unknown_response()

        fhir_tx_url = FHIR_BASE.rstrip("/")
        try:
            resp = _post_transaction_to_fhir(fhir_tx_url, json=bundle, headers=headers, timeout=60)
        except httpx.HTTPError as exc:
            logger.warning("FHIR transaction outcome unknown: %s", exc.__class__.__name__)
            _emit_bundle_audit(
                request=request,
                payload_obj=bundle,
                status="fail",
                http_status=503,
                resource_id=_get_bundle_identifier_value(bundle) or getattr(request, "audit_request_id", ""),
                meta={"errorCode": "TRANSACTION_UNKNOWN"},
            )
            return _transaction_unknown_response()

        if resp.status_code >= 400:
            uncertain = resp.status_code >= 500 or resp.status_code in (408, 429)
            meta = {'errorCode': 'TRANSACTION_UNKNOWN' if uncertain else 'FHIR_VALIDATION_ERROR'}
            _emit_bundle_audit(
                request=request,
                payload_obj=bundle,
                status="fail",
                http_status=resp.status_code,
                resource_id=_get_bundle_identifier_value(bundle) or getattr(request, "audit_request_id", ""),
                meta=meta,
            )
            outcome_payload = _extract_operation_outcome_payload(resp)
            if uncertain:
                return _transaction_unknown_response()
            rejection = outcome_payload or {"errors": ["FHIR server rejected the request."]}
            try:
                rejected = transition_transaction_intent(
                    record, status=HandoverBundleRecord.STATUS_FAILED,
                    response=rejection, response_status=resp.status_code,
                )
            except DatabaseError:
                return _transaction_unknown_response()
            if not rejected:
                return _transaction_unknown_response()
            if outcome_payload is not None:
                return Response(outcome_payload, status=resp.status_code)
            return Response(rejection, status=resp.status_code)

        try:
            payload = resp.json()
        except Exception:
            _emit_bundle_audit(
                request=request,
                payload_obj=bundle,
                status="fail",
                http_status=502,
                resource_id=_get_bundle_identifier_value(bundle) or getattr(request, "audit_request_id", ""),
                meta={"errorCode": "TRANSACTION_UNKNOWN"},
            )
            return _transaction_unknown_response()

        if not isinstance(payload, dict) or payload.get('resourceType') != 'Bundle' or payload.get('type') != 'transaction-response':
            return _transaction_unknown_response()
        try:
            confirmed = transition_transaction_intent(
                record, status=HandoverBundleRecord.STATUS_SUCCEEDED,
                response=payload, response_status=resp.status_code,
            )
        except DatabaseError:
            return _transaction_unknown_response()
        if not confirmed:
            return _transaction_unknown_response()

        _complete_transaction_side_effects(
            request, record=record, bundle=bundle, user_id=user_id, unit_id=resolved_unit_id,
        )
        return Response(payload, status=resp.status_code)


class HandoverEtlReadView(AuthenticatedAPIView):
    authentication_classes = [Auth0JWTAuthentication]
    permission_classes = [ClientCredentialsEtlPermission]

    def get_permissions(self):
        return [permission() for permission in self.permission_classes]

    def get_authenticators(self):
        classes = [authenticator for authenticator in self.authentication_classes if authenticator is not None]
        return [authenticator() for authenticator in classes]

    def get(self, request: HttpRequest, bundle_id: str) -> HttpResponse:
        record = (
            HandoverBundleRecord.objects.filter(bundle_id=bundle_id, status=HandoverBundleRecord.STATUS_SUCCEEDED)
            .only("id", "bundle_id", "request_id", "bundle_json", "encryption_metadata", "expires_at", "created_at")
            .first()
        )
        if not record:
            return Response({"detail": "Not found"}, status=404)
        if record.expires_at <= timezone.now():
            return Response({"detail": "Not found"}, status=404)

        try:
            bundle_json = _resolve_persisted_handover_bundle(record)
        except ClinicalBundleStorageError:
            return Response({"detail": "Stored bundle is unavailable."}, status=503)

        etag = hashlib.sha256(
            json.dumps(bundle_json, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        if request.headers.get("If-None-Match") == f'W/"{etag}"':
            response = HttpResponse(status=304)
            response["ETag"] = f'W/"{etag}"'
            response["Cache-Control"] = "private, no-store"
            response["Vary"] = "Authorization"
            return response

        response = HttpResponse(
            json.dumps(bundle_json, ensure_ascii=False),
            content_type="application/fhir+json",
            status=200,
        )
        response["ETag"] = f'W/"{etag}"'
        response["Cache-Control"] = "private, no-store"
        response["Pragma"] = "no-cache"
        response["Vary"] = "Authorization"
        return response


class AuditLogView(AuthenticatedAPIView):
    def get_permissions(self):
        if self.request.method == "GET":
            return [
                IsAuthenticated(),
                ClinicianAuditPermission(),
                HasAnyScope.required("audit:read", "handover:audit")(),
            ]
        return [
            IsAuthenticated(),
            HasAnyRole.required("nurse", "supervisor", "admin")(),
            HasAnyScope.required("handover:write", "audit:write")(),
        ]

    def get(self, request: HttpRequest) -> Response:
        try:
            limit = int(request.query_params.get("limit", "200"))
        except (TypeError, ValueError):
            limit = 200
        limit = max(10, min(limit, 500))

        requested_unit = str(request.query_params.get("unitId") or "").strip() or None
        authorized_unit_ids, scope_error = _resolve_unit_scope(
            request,
            requested_unit=requested_unit,
            scope_unavailable_detail="Audit unit scope could not be resolved for this token.",
            scope_unavailable_code="audit_unit_scope_unavailable",
            forbidden_detail="Requested audit unit is outside your authorized scope.",
            forbidden_code="audit_forbidden_unit",
        )
        if scope_error is not None:
            return scope_error
        logs = ClientAuditEvent.objects.all()
        if authorized_unit_ids is not None:
            logs = logs.filter(unit_id__in=sorted(authorized_unit_ids))
        if requested_unit:
            logs = logs.filter(unit_id=requested_unit)
        logs = logs[:limit]
        payload = [self._serialize_event(event) for event in logs]
        emit_audit_event(
            event_type="audit_access",
            action="read",
            status="success",
            http_status=200,
            request=request,
            resource_type="ClientAuditEvent",
            resource_id="",
        )
        return Response(payload, status=200)

    def post(self, request: HttpRequest) -> Response:
        invalid_payload = _ensure_json_object(request.data)
        if invalid_payload:
            emit_audit_event(
                event_type="audit_access",
                action="create",
                status="fail",
                http_status=400,
                request=request,
                resource_type="ClientAuditEvent",
                resource_id="",
                meta={"errorCode": "INVALID_PAYLOAD"},
            )
            return invalid_payload
        data = request.data if isinstance(request.data, dict) else {}
        serializer = ClientAuditEventWriteSerializer(data=data)
        if not serializer.is_valid():
            return Response({"errors": ["Invalid audit payload."]}, status=400)
        validated = serializer.validated_data
        authenticated_user_sub = _get_authenticated_user_sub(request)
        payload_user_id = str(validated["userId"])
        if authenticated_user_sub and payload_user_id != authenticated_user_sub:
            emit_audit_event(
                event_type="audit_access",
                action="create",
                status="fail",
                http_status=403,
                request=request,
                resource_type="ClientAuditEvent",
                resource_id="",
                meta={"errorCode": "ACTOR_MISMATCH"},
            )
            return Response({"errors": ["Authenticated audit actor mismatch."]}, status=403)

        _, scope_error = _resolve_unit_scope(
            request,
            requested_unit=str(validated.get("unitId") or "").strip() or None,
            scope_unavailable_detail="Audit unit scope could not be resolved for this token.",
            scope_unavailable_code="audit_unit_scope_unavailable",
            forbidden_detail="Requested audit unit is outside your authorized scope.",
            forbidden_code="audit_forbidden_unit",
        )
        if scope_error is not None:
            return scope_error

        raw_at = validated.get("at")
        occurred_at = parse_datetime(raw_at) if isinstance(raw_at, str) else None
        if occurred_at is None and raw_at is not None and hasattr(raw_at, "tzinfo"):
            occurred_at = raw_at
        if occurred_at is None:
            occurred_at = timezone.now()
        if timezone.is_naive(occurred_at):
            occurred_at = timezone.make_aware(occurred_at, timezone.get_current_timezone())

        event = ClientAuditEvent.objects.create(
            type=str(validated["type"]),
            user_id=payload_user_id,
            patient_id=build_audit_patient_key(validated.get("patientKey")),
            unit_id=str(validated.get("unitId") or ""),
            shift_code=str(validated.get("shiftCode") or ""),
            meta=validated.get("meta"),
            occurred_at=occurred_at,
        )

        emit_audit_event(
            event_type="audit_access",
            action="create",
            status="success",
            http_status=201,
            request=request,
            resource_type="ClientAuditEvent",
            resource_id=str(event.id),
        )

        return Response(self._serialize_event(event), status=201)

    @staticmethod
    def _serialize_event(event: ClientAuditEvent) -> Dict[str, Any]:
        return {
            "id": event.id,
            "type": event.type,
            "userId": event.user_id,
            "patientKey": build_audit_patient_key(event.patient_id) or None,
            "unitId": event.unit_id or None,
            "shiftCode": event.shift_code or None,
            "at": event.occurred_at.isoformat(),
        }
