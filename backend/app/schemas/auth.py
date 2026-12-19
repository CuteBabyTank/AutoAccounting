"""Auth, team and platform-admin request/response schemas."""

from datetime import datetime
from typing import Literal, Optional
from pydantic import BaseModel, EmailStr, Field, field_validator


class GoogleAuthRequest(BaseModel):
    credential: str  # The ID token from Google
    # A first sign-in only creates the account when the person ticked the terms of service + privacy policy box.
    accept_privacy: bool = False


class PasswordLoginRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=256)


class RegisterRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=256)
    accept_privacy: bool = False


class EmailRequest(BaseModel):
    email: EmailStr


class TokenRequest(BaseModel):
    token: str = Field(min_length=10, max_length=200)


class ResetPasswordRequest(BaseModel):
    token: str = Field(min_length=10, max_length=200)
    password: str = Field(min_length=1, max_length=256)


class DevLoginRequest(BaseModel):
    # Omitted: sign in as the platform admin (created on a fresh database).
    email: Optional[EmailStr] = None


class UserResponse(BaseModel):
    id: str
    email: str
    nickname: Optional[str] = None
    avatar: Optional[str] = None  # data: URI of the profile picture
    role: str = "unverified"
    organization_name: Optional[str] = None
    is_active: bool = True
    enterprise_id: Optional[str] = None
    space_id: Optional[str] = None  # the firm (space) this session acts in
    pages_used: Optional[int] = None
    budget: Optional[float] = None
    created_at: datetime

    model_config = {"from_attributes": True}


class TokenResponse(BaseModel):
    token: str
    user: UserResponse


class UpdateMeRequest(BaseModel):
    nickname: Optional[str] = Field(default=None, max_length=100)


# --- Team (firm staff) ---
class InviteRequest(BaseModel):
    """Email someone a link to join the calling firm (``services/invites.py``)."""
    email: EmailStr
    role: Literal["manager", "employee"] = "employee"
    seat_level: Literal["pro", "max"] = "pro"  # the plan seat the person takes (Company / Custom plans)

    @field_validator("email", mode="before")
    @classmethod
    def _trim(cls, value):
        return value.strip() if isinstance(value, str) else value


class UpdateMemberRequest(BaseModel):
    is_active: Optional[bool] = None


class MemberAccess(BaseModel):
    """Areas turned off for this person, and Casper's level (None = the firm default)."""
    off: list[str] = Field(default_factory=list, max_length=40)
    assistant: Optional[str] = Field(default=None, pattern="^(off|read|write)$")


class MemberResponse(BaseModel):
    id: str
    email: str
    nickname: Optional[str] = None
    role: str
    is_active: bool
    created_at: datetime
    access: MemberAccess = Field(default_factory=MemberAccess)
    access_summary: str = "Full access"
    can_edit_access: bool = False
    seat_level: str = "pro"


class FirmUsageResponse(BaseModel):
    organization_name: Optional[str] = None
    pages_used: int
    year: int
    month: int
    budget: float
    billing_enabled: bool


# --- Platform admin ---
class AccountOverview(BaseModel):
    id: str
    email: str
    nickname: Optional[str] = None
    role: str
    is_active: bool
    organization_name: Optional[str] = None
    enterprise_id: Optional[str] = None
    enterprise_email: Optional[str] = None
    pages_used: int = 0
    budget: float = 0.0
    created_at: datetime


class PromoteFirmRequest(BaseModel):
    organization_name: Optional[str] = Field(default=None, max_length=255)


class SetUserRoleRequest(BaseModel):
    role: str = Field(..., pattern="^(enterprise|manager|employee|unverified)$")
    enterprise_id: Optional[str] = None


class SetPageRateRequest(BaseModel):
    """Platform-wide flat rate per extracted page; null turns billing off."""
    page_rate: Optional[float] = Field(default=None, gt=0, le=10_000)


class PageRateResponse(BaseModel):
    page_rate: Optional[float] = None


class AdjustBudgetRequest(BaseModel):
    operation: str = Field(..., pattern="^(add|subtract|set)$")
    amount: float = Field(default=0.0, ge=0, le=1_000_000_000)


class BudgetResponse(BaseModel):
    budget: float = 0.0
