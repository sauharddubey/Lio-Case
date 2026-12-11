import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field

MemberRole = Literal["admin", "buyer", "requester"]

# Request fields an organization may optionally mark as required. (The other
# request fields are always required by the app.)
ConfigurableRequiredField = Literal["vat_id", "department"]


class OrganizationSettings(BaseModel):
    """Per-organization configuration. Stored as JSONB, validated here.

    This is the reference pattern for tenant config: keep the storage flexible,
    but validate the shape at the edge so it can't drift into a free-for-all.
    """

    model_config = ConfigDict(extra="forbid")

    required_fields: list[ConfigurableRequiredField] = Field(default_factory=list)

    # Who may auto-approve, and up to what, is set per member
    # (OrganizationMember.auto_approve_limit). This org-wide policy applies on
    # top (opt-in): never auto-approve a request with an order line that is
    # available in the catalog at a negotiated price (equivalent match) but not
    # used, or whose catalog check could not run.
    auto_approve_block_catalog_matches: bool = False

    @classmethod
    def from_stored(cls, raw: dict | None) -> "OrganizationSettings":
        """Load stored settings, ignoring keys this version no longer knows."""
        known = {k: v for k, v in (raw or {}).items() if k in cls.model_fields}
        return cls(**known)


class OrganizationSettingsUpdate(BaseModel):
    """Partial settings update: only the fields sent are changed."""

    model_config = ConfigDict(extra="forbid")

    required_fields: list[ConfigurableRequiredField] | None = None
    auto_approve_block_catalog_matches: bool | None = None


class OrganizationCreate(BaseModel):
    name: str
    slug: str


class OrganizationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    slug: str
    created_at: datetime
    updated_at: datetime


class MyOrganizationOut(OrganizationOut):
    role: MemberRole


class MemberProfileOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    email: str
    full_name: str | None = None
    avatar_url: str | None = None


class MemberOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID
    user_id: uuid.UUID
    role: MemberRole
    # Requests by this member are auto-approved below this total; None = never.
    auto_approve_limit: float | None = None
    created_at: datetime
    # Named to match the Supabase join key the frontend already renders.
    profiles: MemberProfileOut | None = None


class MemberUpdate(BaseModel):
    """Admin change to a member. ``auto_approve_limit: null`` turns it off."""

    model_config = ConfigDict(extra="forbid")

    auto_approve_limit: float | None = Field(gt=0, le=1_000_000)


class BulkMemberUpdateOut(BaseModel):
    """Result of applying one auto-approval limit to all members."""

    updated: int
    auto_approve_limit: float | None


class InviteOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID
    email: str
    role: str
    invited_by: uuid.UUID
    expires_at: datetime
    accepted_at: datetime | None
    created_at: datetime


class MembersResponse(BaseModel):
    members: list[MemberOut]
    invites: list[InviteOut]


class InviteCreate(BaseModel):
    email: EmailStr
    role: MemberRole = "requester"


class InviteAccept(BaseModel):
    token: str
