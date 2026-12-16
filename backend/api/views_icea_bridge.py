from __future__ import annotations

from typing import Any

from django.utils import timezone
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from backend.api.icea_bridge_service import (
    STORED_BUNDLE_UNAVAILABLE_ERROR,
    expire_icea_bridge_request_if_due,
    enqueue_icea_bridge_request_for_bundle_record,
    load_icea_bridge_settings,
    materialize_icea_bridge_requests_if_due,
    refresh_icea_bridge_request,
    score_configuration_error_code,
    score_configuration_error_detail,
    serialize_bridge_request,
    serialize_bridge_summary,
)
from backend.api.icea_clinical_feedback import icea_patient_risk_enabled, list_patient_risk_summaries
from backend.api.icea_client import ICEA_RECEIVER_CONTRACT_UNVERIFIED, icea_legacy_admission_blocked
from backend.api.icea_pipeline import (
    IceaPipelineConfigurationError,
    IceaPipelineHTTPStatusError,
    IceaPipelineTransportError,
)
from backend.api.models import HandoverBundleRecord, IceaBridgeRequest
from backend.api.pilot_control import (
    evaluate_pilot_feature,
    evaluate_pilot_feature_governance,
    resolve_roles_from_request,
)
from backend.api.views import AuthenticatedAPIView, _resolve_unit_scope
from backend.security.permissions_roles import HasAnyRole

CLINICAL_ROLES = HasAnyRole.required('nurse', 'supervisor', 'admin')
QUERY_ROLES = HasAnyRole.required('supervisor', 'admin')
ACTION_ROLES = HasAnyRole.required('admin')
REFRESHABLE_STATUSES = {
    IceaBridgeRequest.STATUS_ACCEPTED,
    IceaBridgeRequest.STATUS_PENDING,
    IceaBridgeRequest.STATUS_STALE,
}

def _bridge_status_query_gate_response(request, *, unit_id: str | None = None):
    feature = evaluate_pilot_feature_governance(
        'admin_analytics',
        unit_id=unit_id,
        roles=resolve_roles_from_request(request),
    )
    if feature['enabled']:
        return None
    status = 403 if feature['denialReason'] == 'role_out_of_scope' else 503
    return _error_response(
        detail=feature['fallback'],
        code=feature['denialReason'] or 'admin_analytics_disabled',
        status=status,
        feature=feature,
    )


def _truthy(value: str | None) -> bool:
    return str(value or '').strip().lower() in {'1', 'true', 'yes', 'on'}


def _latest_bridge_request(
    *, handover_id: str, scoring_mode: str | None = None,
    authorized_unit_ids: set[str] | None = None, requested_unit: str | None = None,
) -> IceaBridgeRequest | None:
    queryset = IceaBridgeRequest.objects.filter(bundle_id=handover_id)
    if scoring_mode:
        queryset = queryset.filter(scoring_mode=scoring_mode)
    if authorized_unit_ids is not None:
        queryset = queryset.filter(unit_id__in=sorted(authorized_unit_ids))
    if requested_unit:
        queryset = queryset.filter(unit_id=requested_unit)
    if not queryset.exists():
        return None
    materialize_icea_bridge_requests_if_due(queryset)
    return queryset.order_by('-updated_at').first()


def _error_response(*, detail: str, code: str, status: int, **extra: Any) -> Response:
    payload: dict[str, Any] = {'detail': detail, 'code': code}
    if extra:
        payload.update(extra)
    return Response(payload, status=status)


def _stored_bundle_unavailable_response(bridge_request: IceaBridgeRequest) -> Response:
    return _error_response(
        detail='Stored bundle is unavailable.',
        code=STORED_BUNDLE_UNAVAILABLE_ERROR,
        status=503,
        bridgeRequest=serialize_bridge_request(bridge_request),
    )


def _active_handover_record_for_bridge_request(bridge_request: IceaBridgeRequest) -> HandoverBundleRecord | None:
    record = HandoverBundleRecord.objects.filter(
        request_id=bridge_request.request_id,
        status=HandoverBundleRecord.STATUS_SUCCEEDED,
        expires_at__gt=timezone.now(),
    ).first()
    if record is None:
        record = HandoverBundleRecord.objects.filter(
            bundle_id=bridge_request.bundle_id,
            status=HandoverBundleRecord.STATUS_SUCCEEDED,
            expires_at__gt=timezone.now(),
        ).first()
    return record


def _first_query_param(request, *names: str) -> str:
    for name in names:
        value = str(request.query_params.get(name) or '').strip()
        if value:
            return value
    return ''


def _can_query_all_patient_risk(request) -> bool:
    return 'admin' in resolve_roles_from_request(request)


def _resolve_patient_risk_scope(request, *, patient_id: str | None, unit_id: str | None) -> tuple[str | None, Response | None]:
    authorized_unit_ids, scope_error = _resolve_unit_scope(
        request,
        requested_unit=unit_id,
        scope_unavailable_detail='Patient risk unit scope could not be resolved for this token.',
        scope_unavailable_code='icea_patient_risk_unit_scope_unavailable',
        forbidden_detail='Requested unit is outside your authorized scope.',
        forbidden_code='icea_patient_risk_forbidden_unit',
    )
    if scope_error is not None:
        return None, scope_error
    if _can_query_all_patient_risk(request):
        return unit_id, None
    if unit_id:
        return unit_id, None
    if len(authorized_unit_ids) == 1:
        return next(iter(authorized_unit_ids)), None
    if patient_id:
        return None, _error_response(
            detail='unitId is required to resolve patient risk for this user scope.',
            code='icea_patient_risk_unit_required',
            status=400,
        )

    return None, _error_response(
        detail='unitId is required for this role.',
        code='icea_patient_risk_filter_required',
        status=400,
    )


def _resolve_bridge_unit_scope(request, *, requested_unit: str | None) -> tuple[set[str] | None, Response | None]:
    return _resolve_unit_scope(
        request,
        requested_unit=requested_unit,
        scope_unavailable_detail='ICEA bridge unit scope could not be resolved for this token.',
        scope_unavailable_code='icea_bridge_unit_scope_unavailable',
        forbidden_detail='Requested unit is outside your authorized scope.',
        forbidden_code='icea_bridge_forbidden_unit',
    )


class IceaBridgeStatusDetailView(AuthenticatedAPIView):
    permission_classes = [IsAuthenticated, CLINICAL_ROLES]

    def get_permissions(self):
        return [permission() for permission in self.permission_classes]

    def get(self, request, handover_id: str):
        scoring_mode = str(request.query_params.get('scoringMode') or '').strip() or None
        requested_unit = _first_query_param(request, 'unitId') or None
        authorized_unit_ids, scope_error = _resolve_bridge_unit_scope(request, requested_unit=requested_unit)
        if scope_error is not None:
            return scope_error
        bridge_request = _latest_bridge_request(
            handover_id=handover_id, scoring_mode=scoring_mode,
            authorized_unit_ids=authorized_unit_ids, requested_unit=requested_unit,
        )
        if bridge_request is None:
            return _error_response(detail='ICEA bridge request not found.', code='icea_bridge_not_found', status=404)

        settings = load_icea_bridge_settings()
        should_refresh = _truthy(request.query_params.get('refresh'))
        remote_status_supported = bool(settings.enabled and settings.has_remote_status)
        local_status_is_authoritative = not remote_status_supported
        remote_refresh_attempted = False
        remote_error = None
        configuration_error = score_configuration_error_code(
            scoring_mode=bridge_request.scoring_mode,
            settings_obj=settings,
        )

        if should_refresh and remote_status_supported and bridge_request.status in REFRESHABLE_STATUSES:
            remote_refresh_attempted = True
            try:
                refresh_icea_bridge_request(bridge_request)
                bridge_request.refresh_from_db()
            except IceaPipelineConfigurationError as exc:
                remote_error = {'code': exc.detail}
            except IceaPipelineTransportError as exc:
                remote_error = {'code': 'icea_transport_error', 'detail': exc.detail}
            except IceaPipelineHTTPStatusError as exc:
                remote_error = {'code': 'icea_remote_error', 'detail': exc.detail, 'remoteStatus': exc.http_status}
        elif should_refresh and not remote_status_supported:
            remote_error = {'code': 'icea_bridge_status_not_configured'}

        payload: dict[str, Any] = {
            'bridgeRequest': serialize_bridge_request(bridge_request),
            'summary': serialize_bridge_summary(bridge_request),
            'remoteStatusSupported': remote_status_supported,
            'remoteRefreshAttempted': remote_refresh_attempted,
            'localStatusIsAuthoritative': local_status_is_authoritative,
        }
        if configuration_error not in (None, 'icea_bridge_disabled'):
            payload['configurationError'] = {
                'code': configuration_error,
                'detail': score_configuration_error_detail(configuration_error),
            }
        if remote_error is not None:
            payload['remoteError'] = remote_error
        return Response(payload, status=200)


class IceaBridgeStatusQueryView(AuthenticatedAPIView):
    permission_classes = [IsAuthenticated, QUERY_ROLES]

    def get_permissions(self):
        return [permission() for permission in self.permission_classes]

    def get(self, request):
        requested_unit = _first_query_param(request, 'unitId') or None
        authorized_unit_ids, scope_error = _resolve_bridge_unit_scope(request, requested_unit=requested_unit)
        if scope_error is not None:
            return scope_error
        queryset = IceaBridgeRequest.objects.all()
        if authorized_unit_ids is not None:
            queryset = queryset.filter(unit_id__in=sorted(authorized_unit_ids))
        requested_status = ''
        for query_keys, model_key in (
            (('bridgeRequestId',), 'bridge_request_id'),
            (('requestId',), 'request_id'),
            (('handoverId', 'bundleId'), 'bundle_id'),
            (('patientId',), 'patient_id'),
            (('unitId',), 'unit_id'),
            (('shift',), 'shift'),
            (('scoringMode',), 'scoring_mode'),
        ):
            value = _first_query_param(request, *query_keys)
            if value:
                queryset = queryset.filter(**{model_key: value})
        requested_status = _first_query_param(request, 'status')
        try:
            limit = int(request.query_params.get('limit') or 20)
        except (TypeError, ValueError):
            limit = 20
        limit = max(1, min(limit, 100))
        gate = _bridge_status_query_gate_response(
            request,
            unit_id=requested_unit,
        )
        if gate is not None:
            return gate
        materialize_icea_bridge_requests_if_due(queryset)
        if requested_status:
            queryset = queryset.filter(status=requested_status)
        results = [serialize_bridge_request(item) for item in queryset.order_by('-updated_at')[:limit]]
        return Response({'results': results, 'count': len(results)}, status=200)


class IceaBridgeSummaryView(AuthenticatedAPIView):
    permission_classes = [IsAuthenticated, CLINICAL_ROLES]

    def get_permissions(self):
        return [permission() for permission in self.permission_classes]

    def get(self, request, handover_id: str):
        scoring_mode = str(request.query_params.get('scoringMode') or '').strip() or None
        requested_unit = _first_query_param(request, 'unitId') or None
        authorized_unit_ids, scope_error = _resolve_bridge_unit_scope(request, requested_unit=requested_unit)
        if scope_error is not None:
            return scope_error
        bridge_request = _latest_bridge_request(
            handover_id=handover_id, scoring_mode=scoring_mode,
            authorized_unit_ids=authorized_unit_ids, requested_unit=requested_unit,
        )
        if bridge_request is None:
            return _error_response(detail='ICEA bridge request not found.', code='icea_bridge_not_found', status=404)
        return Response({'summary': serialize_bridge_summary(bridge_request)}, status=200)


class IceaPatientRiskSummaryView(AuthenticatedAPIView):
    permission_classes = [IsAuthenticated, CLINICAL_ROLES]

    def get_permissions(self):
        return [permission() for permission in self.permission_classes]

    def get(self, request):
        unit_id = str(request.query_params.get('unitId') or '').strip() or None
        patient_id = str(request.query_params.get('patientId') or '').strip() or None
        effective_unit_id, scope_error = _resolve_patient_risk_scope(
            request, patient_id=patient_id, unit_id=unit_id,
        )
        if scope_error is not None:
            return scope_error
        feature = evaluate_pilot_feature(
            'icea_patient_risk',
            unit_id=effective_unit_id,
            roles=resolve_roles_from_request(request),
        )
        if not icea_patient_risk_enabled() or not feature['enabled']:
            code = feature['denialReason'] or 'icea_patient_risk_disabled'
            if code in {'kill_switch_disabled', 'pilot_control_disabled', 'rollout_paused', 'rollout_no_go'}:
                code = 'icea_patient_risk_disabled'
            status = 403 if feature['denialReason'] == 'role_out_of_scope' else 503
            return _error_response(
                detail=feature['fallback'],
                code=code,
                status=status,
                feature=feature,
            )

        try:
            limit = int(request.query_params.get('limit') or 20)
        except (TypeError, ValueError):
            limit = 20
        limit = max(1, min(limit, 100))

        results = list_patient_risk_summaries(patient_id=patient_id, unit_id=effective_unit_id, limit=limit)
        return Response({'enabled': True, 'results': results, 'count': len(results)}, status=200)


class IceaBridgeRetryView(AuthenticatedAPIView):
    permission_classes = [IsAuthenticated, ACTION_ROLES]

    def get_permissions(self):
        return [permission() for permission in self.permission_classes]

    def post(self, request, bridge_id: int):
        bridge_request = IceaBridgeRequest.objects.filter(id=bridge_id).first()
        if bridge_request is None:
            return _error_response(detail='ICEA bridge request not found.', code='icea_bridge_not_found', status=404)
        bridge_request = expire_icea_bridge_request_if_due(bridge_request)
        request_roles = resolve_roles_from_request(request)

        payload = request.data if isinstance(request.data, dict) else {}
        requested_mode = str(payload.get('scoringMode') or '').strip() or bridge_request.scoring_mode
        if requested_mode not in {
            IceaBridgeRequest.SCORING_MODE_IMMEDIATE,
            IceaBridgeRequest.SCORING_MODE_ENRICHED,
        }:
            return _error_response(detail='Unsupported scoring mode.', code='invalid_scoring_mode', status=400)

        settings = load_icea_bridge_settings()
        scoring_feature = 'icea_enriched_scoring' if requested_mode == IceaBridgeRequest.SCORING_MODE_ENRICHED else 'icea_immediate_scoring'
        if (
            not settings.enabled
            or not settings.allows_mode(requested_mode)
            or not evaluate_pilot_feature(
                'icea_bridge',
                unit_id=bridge_request.unit_id,
                roles=request_roles,
            )['enabled']
            or not evaluate_pilot_feature(
                scoring_feature,
                unit_id=bridge_request.unit_id,
                roles=request_roles,
            )['enabled']
        ):
            return _error_response(
                detail='ICEA bridge is disabled for this scoring mode.',
                code='icea_bridge_disabled',
                status=503,
            )

        configuration_error = score_configuration_error_code(scoring_mode=requested_mode, settings_obj=settings)
        if configuration_error not in (None, 'icea_bridge_disabled'):
            return _error_response(
                detail=score_configuration_error_detail(configuration_error),
                code=configuration_error,
                status=503,
            )

        record = _active_handover_record_for_bridge_request(bridge_request)
        if record is None:
            return _error_response(detail='Local handover bundle not found.', code='handover_bundle_not_found', status=404)

        if icea_legacy_admission_blocked():
            return _error_response(
                detail='Legacy ICEA requests are not admitted for replay.',
                code=ICEA_RECEIVER_CONTRACT_UNVERIFIED,
                status=503,
            )

        retriggered = enqueue_icea_bridge_request_for_bundle_record(
            record=record,
            scoring_mode=requested_mode,
            force_delivery=True,
        )
        if retriggered is None:
            return _error_response(
                detail='ICEA bridge is disabled for this scoring mode.',
                code='icea_bridge_disabled',
                status=503,
            )
        if retriggered.status == IceaBridgeRequest.STATUS_FAILED and retriggered.last_error == STORED_BUNDLE_UNAVAILABLE_ERROR:
            return _stored_bundle_unavailable_response(retriggered)
        retriggered.refresh_from_db()
        return Response({'bridgeRequest': serialize_bridge_request(retriggered)}, status=202)



