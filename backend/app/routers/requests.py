import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Response, UploadFile, status
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.core.deps import get_current_membership, require_buyer_or_admin
from app.db.session import get_db
from app.models import (
    CommodityGroup,
    OrderLine,
    Organization,
    OrganizationMember,
    ProcurementRequest,
    RequestActivity,
    RequestDocument,
)
from app.schemas.organizations import OrganizationSettings
from app.schemas.requests import (
    ApprovalDecision,
    OrderLineIn,
    RequestActivityOut,
    RequestCreate,
    RequestOut,
    RequestUpdate,
    StatusUpdate,
)
from app.services import approval
from app.services.catalog import LineQuery, catalog_snapshot

router = APIRouter(prefix="/requests", tags=["requests"])

MAX_PDF_BYTES = 10 * 1024 * 1024

# Human-readable labels for the fields we track in the activity log.
_FIELD_LABELS = {
    "requestor_name": "requestor",
    "title": "title",
    "vendor_name": "vendor",
    "vat_id": "tax ID",
    "commodity_group_id": "commodity group",
    "total_cost": "total cost",
    "department": "department",
    "order_lines": "order lines",
}


def _load_request_options():
    return (
        selectinload(ProcurementRequest.order_lines),
        selectinload(ProcurementRequest.commodity_group),
    )


def _get_org_request(
    db: Session, request_id: uuid.UUID, organization_id: uuid.UUID
) -> ProcurementRequest:
    request = db.scalar(
        select(ProcurementRequest)
        .options(*_load_request_options())
        # Refresh already-loaded relationships (e.g. after an update commit).
        .execution_options(populate_existing=True)
        .where(
            ProcurementRequest.id == request_id,
            ProcurementRequest.organization_id == organization_id,
        )
    )
    if request is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Request not found or you do not have permission to access it",
        )
    return request


def _validate_commodity_group(db: Session, commodity_group_id: int) -> None:
    if db.get(CommodityGroup, commodity_group_id) is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Unknown commodity group id: {commodity_group_id}",
        )


def _catalog_check(
    db: Session,
    organization_id: uuid.UUID,
    lines: list[OrderLineIn],
    release_db: bool = False,
) -> tuple[list[list[dict] | None], str | None]:
    """Snapshot catalog alternatives per order line, plus an activity summary.

    Runs on the server at submission, so the approver always sees the check,
    whatever the client did. Never blocks the request (see catalog_snapshot).
    Matches are cached, so after the form's preview this needs no model call.
    """
    snapshot = catalog_snapshot(
        [
            LineQuery(
                description=line.position_description,
                quantity=float(line.amount),
                unit=line.unit,
                unit_price=float(line.unit_price),
            )
            for line in lines
        ],
        organization_id,
        db,
        release_db,
    )
    matched = sum(1 for matches in snapshot if matches)
    if not matched:
        return snapshot, None
    savings = sum(
        max([0.0] + [m["totalSavings"] or 0.0 for m in matches])
        for matches in snapshot
        if matches
    )
    summary = (
        f"Catalog check: {matched} line{'s' if matched != 1 else ''} available "
        "at negotiated prices"
        + (f" (potential savings ${savings:,.2f})" if savings > 0 else "")
    )
    return snapshot, summary


def _enforce_required_fields(
    db: Session, organization_id: uuid.UUID, payload: RequestCreate | RequestUpdate
) -> None:
    """Enforce the org's configurable required fields (see OrganizationSettings)."""
    required = _org_settings(db, organization_id).required_fields
    missing = [field for field in required if not getattr(payload, field, None)]
    if missing:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Missing fields required by your organization: {', '.join(missing)}",
        )


def _org_settings(db: Session, organization_id: uuid.UUID) -> OrganizationSettings:
    org = db.get(Organization, organization_id)
    return OrganizationSettings.from_stored(org.settings if org else None)


def _member_limit(
    db: Session, organization_id: uuid.UUID, user_id: uuid.UUID | None
) -> float | None:
    """Auto-approval limit of a member of this organization (None = none)."""
    if user_id is None:
        return None
    member = db.scalar(
        select(OrganizationMember).where(
            OrganizationMember.organization_id == organization_id,
            OrganizationMember.user_id == user_id,
        )
    )
    if member is None or member.auto_approve_limit is None:
        return None
    return float(member.auto_approve_limit)


def _auto_approval(
    db: Session,
    organization_id: uuid.UUID,
    creator_limit: float | None,
    total_cost: float,
    vendor_name: str,
    lines: list[OrderLineIn],
    catalog: list[list[dict] | None],
) -> approval.AutoApprovalDecision:
    """Apply the creator's auto-approval limit (and the org's catalog policy)."""
    if creator_limit is None:  # most members: no further queries needed
        return approval.evaluate(None, False, 0, vendor_name, [])
    return approval.evaluate(
        creator_limit,
        _org_settings(db, organization_id).auto_approve_block_catalog_matches,
        approval.request_total(
            total_cost, [(line.unit_price, line.amount, line.total_price) for line in lines]
        ),
        vendor_name,
        [
            (float(line.unit_price), float(line.amount), float(line.total_price), catalog[i])
            for i, line in enumerate(lines)
        ],
    )


def _set_auto_approved(request: ProcurementRequest, approved: bool) -> None:
    request.approval_status = "approved" if approved else "pending"
    request.approved_at = datetime.now(timezone.utc) if approved else None
    request.approved_by = None
    request.auto_approved = approved


def _recheck_auto_approval(
    db: Session,
    request: ProcurementRequest,
    membership: OrganizationMember,
    payload: RequestUpdate,
    catalog: list[list[dict] | None],
    changed: list[str],
) -> tuple[str, str] | None:
    """Re-check a pending or auto-approved request after an edit.

    Runs when what is bought, its amount or its vendor changes. The creator's
    limit applies, and only the creator's own edits use that authority: an
    edit by anyone else never approves, and it revokes an auto-approval.
    Manual approvals and rejections are left alone. Updates the request and
    returns the activity entry to log, if any.
    """
    was_auto = request.approval_status == "approved" and request.auto_approved
    if not (request.approval_status == "pending" or was_auto) or not (
        {"order_lines", "total_cost", "vendor_name"} & set(changed)
    ):
        return None

    creator = request.created_by or request.user_id
    by_creator = membership.user_id == creator
    decision = _auto_approval(
        db,
        membership.organization_id,
        _member_limit(db, membership.organization_id, creator),
        payload.total_cost,
        payload.vendor_name,
        payload.order_lines,
        catalog,
    )
    if was_auto and not (decision.approve and by_creator):
        # An auto-approval only holds while the request still qualifies and
        # was changed by the requester themselves.
        _set_auto_approved(request, False)
        if not by_creator:
            reason = "edited by someone other than the requester"
        else:
            reason = decision.reason or "the requester no longer has an auto-approval limit"
        return ("auto_approval_revoked", f"Back to pending approval: {reason}")
    if not was_auto and decision.approve:
        if by_creator:
            _set_auto_approved(request, True)
            return ("auto_approved", decision.reason)
        return (
            "auto_approval_skipped",
            "Needs approval: edited by someone other than the requester",
        )
    if not was_auto and decision.reason:
        return ("auto_approval_skipped", decision.reason)
    return None


def _log_activity(
    db: Session,
    request_id: uuid.UUID,
    actor_id: uuid.UUID | None,
    action: str,
    summary: str,
    detail: dict | None = None,
) -> None:
    db.add(
        RequestActivity(
            # Set per entry: entries written in one transaction would otherwise
            # share the database's transaction timestamp and sort randomly.
            created_at=datetime.now(timezone.utc),
            request_id=request_id,
            actor_id=actor_id,
            action=action,
            summary=summary,
            detail=detail,
        )
    )


def _order_lines_signature(lines) -> list[tuple]:
    return [
        (
            line.position_description,
            float(line.unit_price),
            float(line.amount),
            line.unit,
            float(line.total_price),
        )
        for line in lines
    ]


def _changed_fields(request: ProcurementRequest, payload: RequestUpdate) -> list[str]:
    """Return the field keys whose value differs between the request and payload."""
    changed: list[str] = []
    if request.requestor_name != payload.requestor_name:
        changed.append("requestor_name")
    if request.title != payload.title:
        changed.append("title")
    if request.vendor_name != payload.vendor_name:
        changed.append("vendor_name")
    if (request.vat_id or "") != (payload.vat_id or ""):
        changed.append("vat_id")
    if request.commodity_group_id != payload.commodity_group_id:
        changed.append("commodity_group_id")
    if float(request.total_cost or 0) != float(payload.total_cost or 0):
        changed.append("total_cost")
    if (request.department or "") != (payload.department or ""):
        changed.append("department")
    old_lines = _order_lines_signature(
        sorted(request.order_lines, key=lambda line: line.line_order)
    )
    new_lines = _order_lines_signature(payload.order_lines)
    if old_lines != new_lines:
        changed.append("order_lines")
    return changed


@router.get("", response_model=list[RequestOut])
def list_requests(
    membership: OrganizationMember = Depends(get_current_membership),
    db: Session = Depends(get_db),
) -> list[RequestOut]:
    requests = db.scalars(
        select(ProcurementRequest)
        .options(*_load_request_options())
        .where(ProcurementRequest.organization_id == membership.organization_id)
        .order_by(ProcurementRequest.created_at.desc())
    )
    return [RequestOut.model_validate(r) for r in requests]


@router.get("/{request_id}", response_model=RequestOut)
def get_request(
    request_id: uuid.UUID,
    membership: OrganizationMember = Depends(get_current_membership),
    db: Session = Depends(get_db),
) -> RequestOut:
    return RequestOut.model_validate(
        _get_org_request(db, request_id, membership.organization_id)
    )


@router.post("", response_model=RequestOut, status_code=status.HTTP_201_CREATED)
def create_request(
    payload: RequestCreate,
    membership: OrganizationMember = Depends(get_current_membership),
    db: Session = Depends(get_db),
) -> RequestOut:
    _validate_commodity_group(db, payload.commodity_group_id)
    _enforce_required_fields(db, membership.organization_id, payload)

    # Nothing loaded so far is modified later, so the connection can be
    # released while the (possibly uncached) catalog check runs.
    catalog, catalog_summary = _catalog_check(
        db, membership.organization_id, payload.order_lines, release_db=True
    )

    # Vendor fields are already cleaned up during extraction, so we can persist
    # them directly here.
    request = ProcurementRequest(
        user_id=membership.user_id,
        requestor_name=payload.requestor_name,
        title=payload.title,
        vendor_name=payload.vendor_name,
        vat_id=payload.vat_id,
        commodity_group_id=payload.commodity_group_id,
        total_cost=payload.total_cost,
        department=payload.department,
        organization_id=membership.organization_id,
        created_by=membership.user_id,
        status="open",
    )
    request.order_lines = [
        OrderLine(
            position_description=line.position_description,
            unit_price=line.unit_price,
            amount=line.amount,
            unit=line.unit,
            total_price=line.total_price,
            line_order=index + 1,
            catalog_matches=catalog[index],
        )
        for index, line in enumerate(payload.order_lines)
    ]
    decision = _auto_approval(
        db,
        membership.organization_id,
        # the creator is the caller: their limit is already loaded
        (
            float(membership.auto_approve_limit)
            if membership.auto_approve_limit is not None
            else None
        ),
        payload.total_cost,
        payload.vendor_name,
        payload.order_lines,
        catalog,
    )
    if decision.approve:
        # Approved by the requester's limit, not a person.
        _set_auto_approved(request, True)

    db.add(request)
    db.flush()
    _log_activity(db, request.id, membership.user_id, "created", "Request created")
    if catalog_summary:
        _log_activity(db, request.id, None, "catalog_check", catalog_summary)
    if decision.reason:
        action = "auto_approved" if decision.approve else "auto_approval_skipped"
        _log_activity(db, request.id, None, action, decision.reason)
    db.commit()

    request = _get_org_request(db, request.id, membership.organization_id)
    return RequestOut.model_validate(request)


@router.put("/{request_id}", response_model=RequestOut)
def update_request(
    request_id: uuid.UUID,
    payload: RequestUpdate,
    membership: OrganizationMember = Depends(get_current_membership),
    db: Session = Depends(get_db),
) -> RequestOut:
    request = _get_org_request(db, request_id, membership.organization_id)
    _validate_commodity_group(db, payload.commodity_group_id)
    _enforce_required_fields(db, membership.organization_id, payload)

    changed = _changed_fields(request, payload)
    catalog_summary = None
    if "order_lines" in changed:
        catalog, catalog_summary = _catalog_check(
            db, membership.organization_id, payload.order_lines
        )
    else:
        # Same lines: keep the snapshot taken when they were submitted.
        previous = sorted(request.order_lines, key=lambda line: line.line_order)
        catalog = [line.catalog_matches for line in previous]

    request.requestor_name = payload.requestor_name
    request.title = payload.title
    request.vendor_name = payload.vendor_name
    request.vat_id = payload.vat_id
    request.commodity_group_id = payload.commodity_group_id
    request.total_cost = payload.total_cost
    request.department = payload.department

    # Replace order lines (same semantics as the original delete-and-insert).
    request.order_lines = [
        OrderLine(
            position_description=line.position_description,
            unit_price=line.unit_price,
            amount=line.amount,
            unit=line.unit,
            total_price=line.total_price,
            line_order=index + 1,
            catalog_matches=catalog[index],
        )
        for index, line in enumerate(payload.order_lines)
    ]

    approval_log = _recheck_auto_approval(
        db, request, membership, payload, catalog, changed
    )

    if changed:
        labels = [_FIELD_LABELS.get(f, f) for f in changed]
        _log_activity(
            db,
            request.id,
            membership.user_id,
            "updated",
            f"Updated {', '.join(labels)}",
            {"changed_fields": changed},
        )
    if catalog_summary:
        _log_activity(db, request.id, None, "catalog_check", catalog_summary)
    if approval_log:
        _log_activity(db, request.id, None, *approval_log)
    db.commit()

    request = _get_org_request(db, request_id, membership.organization_id)
    return RequestOut.model_validate(request)


@router.patch("/{request_id}/status", response_model=RequestOut)
def update_status(
    request_id: uuid.UUID,
    payload: StatusUpdate,
    membership: OrganizationMember = Depends(get_current_membership),
    db: Session = Depends(get_db),
) -> RequestOut:
    request = _get_org_request(db, request_id, membership.organization_id)

    if request.status != payload.status:
        _log_activity(
            db,
            request.id,
            membership.user_id,
            "status_changed",
            f"Status changed from {request.status} to {payload.status}",
            {"from": request.status, "to": payload.status},
        )
        request.status = payload.status
        db.commit()

    request = _get_org_request(db, request_id, membership.organization_id)
    return RequestOut.model_validate(request)


@router.patch("/{request_id}/approval", response_model=RequestOut)
def decide_approval(
    request_id: uuid.UUID,
    payload: ApprovalDecision,
    membership: OrganizationMember = Depends(require_buyer_or_admin),
    db: Session = Depends(get_db),
) -> RequestOut:
    """Approve or reject a pending request (buyers and admins only)."""
    request = _get_org_request(db, request_id, membership.organization_id)

    if request.approval_status != "pending":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Request has already been {request.approval_status}.",
        )

    request.approval_status = payload.decision
    request.approved_by = membership.user_id
    request.approved_at = datetime.now(timezone.utc)
    _log_activity(
        db,
        request.id,
        membership.user_id,
        payload.decision,
        f"Request {payload.decision}",
    )
    db.commit()

    request = _get_org_request(db, request_id, membership.organization_id)
    return RequestOut.model_validate(request)


@router.get("/{request_id}/activity", response_model=list[RequestActivityOut])
def get_activity(
    request_id: uuid.UUID,
    membership: OrganizationMember = Depends(get_current_membership),
    db: Session = Depends(get_db),
) -> list[RequestActivityOut]:
    _get_org_request(db, request_id, membership.organization_id)  # scope check
    activity = db.scalars(
        select(RequestActivity)
        .where(RequestActivity.request_id == request_id)
        .order_by(RequestActivity.created_at.desc())
    )
    return [RequestActivityOut.model_validate(a) for a in activity]


@router.put("/{request_id}/document", status_code=status.HTTP_204_NO_CONTENT)
async def upload_document(
    request_id: uuid.UUID,
    file: UploadFile,
    membership: OrganizationMember = Depends(get_current_membership),
    db: Session = Depends(get_db),
) -> None:
    """Attach (or replace) the original PDF for a request."""
    request = _get_org_request(db, request_id, membership.organization_id)

    if file.content_type not in ("application/pdf", "application/x-pdf"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Please upload a PDF file"
        )
    content = await file.read()
    if len(content) > MAX_PDF_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail="PDF exceeds the 10MB limit",
        )

    document = db.scalar(
        select(RequestDocument).where(RequestDocument.request_id == request.id)
    )
    if document is None:
        document = RequestDocument(request_id=request.id)
        db.add(document)
    document.filename = file.filename or "document.pdf"
    document.content_type = "application/pdf"
    document.content = content

    _log_activity(
        db,
        request.id,
        membership.user_id,
        "document_attached",
        f"Attached document {document.filename}",
    )
    db.commit()


@router.get("/{request_id}/document")
def get_document(
    request_id: uuid.UUID,
    membership: OrganizationMember = Depends(get_current_membership),
    db: Session = Depends(get_db),
) -> Response:
    _get_org_request(db, request_id, membership.organization_id)  # scope check
    document = db.scalar(
        select(RequestDocument).where(RequestDocument.request_id == request_id)
    )
    if document is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="No document attached"
        )
    return Response(
        content=document.content,
        media_type=document.content_type,
        headers={"Content-Disposition": f'inline; filename="{document.filename}"'},
    )


@router.delete("/{request_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_request(
    request_id: uuid.UUID,
    membership: OrganizationMember = Depends(get_current_membership),
    db: Session = Depends(get_db),
) -> None:
    request = _get_org_request(db, request_id, membership.organization_id)
    db.delete(request)  # order lines, activity, document cascade
    db.commit()
