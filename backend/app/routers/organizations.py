import secrets
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.core.deps import get_current_membership, get_current_user, require_org_admin
from app.db.session import get_db
from app.models import (
    Organization,
    OrganizationInvite,
    OrganizationMember,
    Profile,
    User,
)
from app.schemas.organizations import (
    BulkMemberUpdateOut,
    InviteAccept,
    InviteCreate,
    InviteOut,
    MemberOut,
    MemberProfileOut,
    MembersResponse,
    MemberUpdate,
    MyOrganizationOut,
    OrganizationCreate,
    OrganizationOut,
    OrganizationSettings,
    OrganizationSettingsUpdate,
)

router = APIRouter(prefix="/organizations", tags=["organizations"])

INVITE_EXPIRY_DAYS = 7


@router.post("", response_model=MyOrganizationOut, status_code=status.HTTP_201_CREATED)
def create_organization(
    payload: OrganizationCreate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> MyOrganizationOut:
    existing = db.scalar(select(Organization).where(Organization.slug == payload.slug))
    if existing is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "An organization with this name already exists. "
                "Please choose a different name."
            ),
        )

    # Organization + admin membership in one transaction (the original had to
    # manually roll back the org insert if the membership insert failed).
    org = Organization(name=payload.name, slug=payload.slug)
    db.add(org)
    db.flush()
    db.add(
        OrganizationMember(organization_id=org.id, user_id=user.id, role="admin")
    )
    db.commit()

    return MyOrganizationOut(
        **OrganizationOut.model_validate(org).model_dump(), role="admin"
    )


@router.get("/me", response_model=MyOrganizationOut)
def get_my_organization(
    membership: OrganizationMember = Depends(get_current_membership),
    db: Session = Depends(get_db),
) -> MyOrganizationOut:
    org = db.get(Organization, membership.organization_id)
    if org is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Organization not found"
        )
    return MyOrganizationOut(
        **OrganizationOut.model_validate(org).model_dump(), role=membership.role
    )


@router.get("/me/settings", response_model=OrganizationSettings)
def get_settings(
    membership: OrganizationMember = Depends(get_current_membership),
    db: Session = Depends(get_db),
) -> OrganizationSettings:
    org = db.get(Organization, membership.organization_id)
    return OrganizationSettings.from_stored(org.settings)


@router.patch("/me/settings", response_model=OrganizationSettings)
def update_settings(
    payload: OrganizationSettingsUpdate,
    membership: OrganizationMember = Depends(require_org_admin),
    db: Session = Depends(get_db),
) -> OrganizationSettings:
    """Update the settings sent; everything else is kept (merge, not replace)."""
    org = db.get(Organization, membership.organization_id)
    current = OrganizationSettings.from_stored(org.settings)
    changes = payload.model_dump(exclude_unset=True)
    if any(value is None for value in changes.values()):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Settings can't be set to null; send a value or leave the field out",
        )
    merged = OrganizationSettings(**{**current.model_dump(), **changes})
    org.settings = merged.model_dump()
    db.commit()
    return merged


@router.get("/me/members", response_model=MembersResponse)
def get_members(
    membership: OrganizationMember = Depends(get_current_membership),
    db: Session = Depends(get_db),
) -> MembersResponse:
    members = db.scalars(
        select(OrganizationMember)
        .where(OrganizationMember.organization_id == membership.organization_id)
        .order_by(OrganizationMember.created_at.asc())
    ).all()

    profiles = {
        p.id: p
        for p in db.scalars(
            select(Profile).where(Profile.id.in_([m.user_id for m in members]))
        )
    }

    invites = db.scalars(
        select(OrganizationInvite)
        .where(
            OrganizationInvite.organization_id == membership.organization_id,
            OrganizationInvite.accepted_at.is_(None),
        )
        .order_by(OrganizationInvite.created_at.desc())
    ).all()

    member_out = [
        MemberOut(
            id=m.id,
            organization_id=m.organization_id,
            user_id=m.user_id,
            role=m.role,
            auto_approve_limit=(
                float(m.auto_approve_limit) if m.auto_approve_limit is not None else None
            ),
            created_at=m.created_at,
            profiles=(
                MemberProfileOut.model_validate(profiles[m.user_id])
                if m.user_id in profiles
                else None
            ),
        )
        for m in members
    ]
    return MembersResponse(
        members=member_out,
        invites=[InviteOut.model_validate(i) for i in invites],
    )


@router.patch("/me/members", response_model=BulkMemberUpdateOut)
def update_all_members(
    payload: MemberUpdate,
    membership: OrganizationMember = Depends(require_org_admin),
    db: Session = Depends(get_db),
) -> BulkMemberUpdateOut:
    """Apply one auto-approval limit to every current member (admins only).

    ``auto_approve_limit: null`` turns auto-approval off for everyone. Members
    who join later start without a limit; individual limits can be changed
    afterwards.
    """
    result = db.execute(
        update(OrganizationMember)
        .where(OrganizationMember.organization_id == membership.organization_id)
        .values(auto_approve_limit=payload.auto_approve_limit)
    )
    db.commit()
    return BulkMemberUpdateOut(
        updated=result.rowcount, auto_approve_limit=payload.auto_approve_limit
    )


@router.patch("/me/members/{member_id}", response_model=MemberOut)
def update_member(
    member_id: uuid.UUID,
    payload: MemberUpdate,
    membership: OrganizationMember = Depends(require_org_admin),
    db: Session = Depends(get_db),
) -> MemberOut:
    """Set a member's auto-approval limit (admins only, same organization)."""
    member = db.get(OrganizationMember, member_id)
    if member is None or member.organization_id != membership.organization_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Member not found")
    member.auto_approve_limit = payload.auto_approve_limit
    db.commit()
    profile = db.get(Profile, member.user_id)
    return MemberOut(
        id=member.id,
        organization_id=member.organization_id,
        user_id=member.user_id,
        role=member.role,
        auto_approve_limit=payload.auto_approve_limit,
        created_at=member.created_at,
        profiles=MemberProfileOut.model_validate(profile) if profile else None,
    )


@router.post(
    "/me/invites", response_model=InviteOut, status_code=status.HTTP_201_CREATED
)
def create_invite(
    payload: InviteCreate,
    membership: OrganizationMember = Depends(require_org_admin),
    db: Session = Depends(get_db),
) -> InviteOut:
    email = payload.email.lower()
    org_id = membership.organization_id

    # Already a member?
    existing_profile = db.scalar(select(Profile).where(Profile.email == email))
    if existing_profile is not None:
        existing_member = db.scalar(
            select(OrganizationMember).where(
                OrganizationMember.organization_id == org_id,
                OrganizationMember.user_id == existing_profile.id,
            )
        )
        if existing_member is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="User is already a member of this organization.",
            )

    # Pending invite already exists?
    existing_invite = db.scalar(
        select(OrganizationInvite).where(
            OrganizationInvite.organization_id == org_id,
            OrganizationInvite.email == email,
            OrganizationInvite.accepted_at.is_(None),
        )
    )
    if existing_invite is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An invitation has already been sent to this email.",
        )

    invite = OrganizationInvite(
        organization_id=org_id,
        email=email,
        role=payload.role,
        invited_by=membership.user_id,
        token=secrets.token_hex(32),
        expires_at=datetime.now(timezone.utc) + timedelta(days=INVITE_EXPIRY_DAYS),
    )
    db.add(invite)
    db.commit()

    # NOTE: No invitation email is sent — invites are tracked in the DB only.
    return InviteOut.model_validate(invite)


@router.delete("/me/invites/{invite_id}", status_code=status.HTTP_204_NO_CONTENT)
def cancel_invite(
    invite_id: uuid.UUID,
    membership: OrganizationMember = Depends(require_org_admin),
    db: Session = Depends(get_db),
) -> None:
    invite = db.scalar(
        select(OrganizationInvite).where(
            OrganizationInvite.id == invite_id,
            OrganizationInvite.organization_id == membership.organization_id,
        )
    )
    if invite is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Invite not found"
        )
    db.delete(invite)
    db.commit()


@router.post("/invites/accept", response_model=MyOrganizationOut)
def accept_invite(
    payload: InviteAccept,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> MyOrganizationOut:
    invite = db.scalar(
        select(OrganizationInvite).where(
            OrganizationInvite.token == payload.token,
            OrganizationInvite.accepted_at.is_(None),
        )
    )
    if invite is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Invalid or expired invite."
        )

    expires_at = invite.expires_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if expires_at < datetime.now(timezone.utc):
        raise HTTPException(
            status_code=status.HTTP_410_GONE, detail="This invite has expired."
        )

    profile = db.get(Profile, user.id)
    if profile is None or profile.email != invite.email:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This invite was sent to a different email address.",
        )

    db.add(
        OrganizationMember(
            organization_id=invite.organization_id,
            user_id=user.id,
            role=invite.role,
        )
    )
    invite.accepted_at = datetime.now(timezone.utc)
    db.commit()

    org = db.get(Organization, invite.organization_id)
    return MyOrganizationOut(
        **OrganizationOut.model_validate(org).model_dump(), role=invite.role
    )
