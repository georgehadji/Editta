"""Tenants, users and magic-link authentication — invite-only.

Access model
------------
A user can sign in to a tenant only if an account already exists for that email in
that tenant. Accounts are created by a tenant admin (`invite_user`) or, for a tenant's
first admin, by `bootstrap_tenant` (the `editta create-tenant` CLI). Signing in never
creates an account. The previous behaviour — any email that asked for a link was made
an editor of any tenant, and the JSON API returned the login token in its response —
let anyone who knew a tenant's id read its unpublished manuscripts.

  * `request_login` emails a link only to an existing user and behaves identically
    otherwise, so the endpoint does not reveal which emails have accounts.
  * `complete_login` verifies the signed token and requires the account to still exist.
    A link works once: confirming it records the sign-in time, and a link issued before
    that time is refused.
  * `authenticate_session` re-checks the account on every request: removing a user
    (`remove_user`, the `editta remove-user` CLI) revokes their sessions instead of
    leaving a 30-day cookie valid.

Every user lookup runs inside a tenant-scoped transaction (`UserStore`), so these
pre-authentication paths are subject to row-level security like everything else.
"""

import re
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from email_validator import EmailNotValidError, validate_email
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from editta.adapters.persistence.repositories import TenantRepository, UserRepository
from editta.domain.errors import EdittaError, NotFound, PermissionDenied

MAGIC_LINK_MAX_AGE_SECONDS = 900
SESSION_MAX_AGE_SECONDS = 60 * 60 * 24 * 30
_MAGIC_LINK_SALT = "magic-link"
_SESSION_SALT = "session-cookie"

ROLES = frozenset({"admin", "editor"})
_EMAIL_SHAPE = re.compile(r"[^@\s]+@[^@\s]+")

# Opens one tenant-scoped (RLS) transaction with a UserRepository bound to it.
UserStore = Callable[[UUID], AbstractAsyncContextManager[UserRepository]]
# Opens one transaction with a TenantRepository (the tenants table has no RLS).
TenantStore = Callable[[], AbstractAsyncContextManager[TenantRepository]]


class InvalidEmail(EdittaError):
    pass


class InvalidMagicLink(EdittaError):
    pass


class InvalidSession(EdittaError):
    pass


@dataclass(frozen=True, slots=True)
class LoginLink:
    to_email: str
    url: str


def session_rate_limit_subject(cookie: str, session_secret: str) -> str | None:
    """User id from a *validly signed* session cookie, else None. Rate limiting keys on
    this rather than the raw cookie, which a client can rotate at will to dodge
    per-IP limits."""
    serializer = URLSafeTimedSerializer(session_secret, salt=_SESSION_SALT)
    try:
        payload = serializer.loads(cookie, max_age=SESSION_MAX_AGE_SECONDS)
    except BadSignature:  # includes SignatureExpired
        return None
    return str(payload.get("user_id")) if isinstance(payload, dict) else None


@dataclass(frozen=True, slots=True)
class AuthenticatedUser:
    tenant_id: UUID
    user_id: UUID
    email: str
    role: str

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"


def normalize_email(email: str) -> str:
    """The one spelling an account is stored and looked up under. A domain has two:
    browsers submit `παράδειγμα.ελ` as `xn--...`, while people and the JSON API write it
    in Unicode. Plain addresses skip the library, which refuses `dev@localhost`."""
    cleaned = email.strip().lower()
    if not _EMAIL_SHAPE.fullmatch(cleaned):
        raise InvalidEmail(f"not a valid email address: {email!r}")
    if cleaned.isascii() and "xn--" not in cleaned:
        return cleaned
    try:
        return validate_email(cleaned, check_deliverability=False).normalized.lower()
    except EmailNotValidError as exc:
        raise InvalidEmail(f"not a valid email address: {email!r}") from exc


def login_link(base_url: str, tenant_id: UUID, token: str) -> str:
    return f"{base_url.rstrip('/')}/t/{tenant_id}/auth/click?token={token}"


class AccountService:
    def __init__(
        self,
        *,
        users: UserStore,
        session_secret: str,
        tenants: TenantStore | None = None,
    ) -> None:
        self._users = users
        self._tenants = tenants
        self._magic_link_serializer = URLSafeTimedSerializer(session_secret, salt=_MAGIC_LINK_SALT)
        self._session_serializer = URLSafeTimedSerializer(session_secret, salt=_SESSION_SALT)

    # --- provisioning ---------------------------------------------------------------

    async def bootstrap_tenant(self, *, name: str, admin_email: str) -> AuthenticatedUser:
        """Create a tenant and its first admin. Operator-only (CLI); never exposed
        over HTTP."""
        if self._tenants is None:
            raise EdittaError("tenant provisioning is not configured")
        admin_email = normalize_email(admin_email)  # before the tenant exists
        async with self._tenants() as tenants:
            tenant = await tenants.create(name=name)
            tenant_id = tenant.id
        try:
            return await self.provision_user(tenant_id=tenant_id, email=admin_email, role="admin")
        except Exception as exc:
            # The tenant is committed. Name it, so a retry does not create a second one.
            raise EdittaError(
                f"tenant {tenant_id} was created but its admin was not; finish with: "
                f"editta add-user --tenant {tenant_id} --email {admin_email} --role admin"
            ) from exc

    async def invite_user(
        self, *, actor: AuthenticatedUser, email: str, role: str = "editor"
    ) -> AuthenticatedUser:
        """Admins add users to their own tenant. Idempotent for an existing email."""
        if not actor.is_admin:
            raise PermissionDenied("only a tenant admin can invite users")
        return await self.provision_user(tenant_id=actor.tenant_id, email=email, role=role)

    async def provision_user(
        self, *, tenant_id: UUID, email: str, role: str = "editor"
    ) -> AuthenticatedUser:
        """Add a user without an authorization check — for `invite_user` after its check
        and for operators (CLI). Never call it from an HTTP route directly."""
        if role not in ROLES:
            raise EdittaError(f"unknown role: {role!r}")
        email = normalize_email(email)
        async with self._users(tenant_id) as users:
            user = await users.get_by_email(tenant_id, email)
            if user is None:
                user = await users.create(tenant_id=tenant_id, email=email, role=role)
            return AuthenticatedUser(tenant_id, user.id, user.email, user.role)

    async def remove_user(self, *, tenant_id: UUID, email: str) -> str:
        """Delete an account, which ends its sessions and unused sign-in links. Returns
        the address removed. Operator-only (CLI): no authorization check."""
        email = normalize_email(email)
        async with self._users(tenant_id) as users:
            if not await users.delete(tenant_id, email):
                raise NotFound(f"no user {email} in tenant {tenant_id}")
        return email

    # --- login ----------------------------------------------------------------------

    async def request_login(
        self, *, tenant_id: UUID, email: str, base_url: str
    ) -> LoginLink | None:
        """The sign-in email to send, if this email has an account in this tenant.

        Returns it instead of sending it: callers send in the background *after*
        responding, so a known and an unknown email take the same time and get the same
        status even when SMTP is slow or down (otherwise response time and 500s on
        delivery failures revealed which emails have accounts). Callers must never put
        the link in an HTTP response outside local development.
        """
        try:
            email = normalize_email(email)
        except InvalidEmail:
            return None  # no account can have it; answer as for any unknown address
        async with self._users(tenant_id) as users:
            user = await users.get_by_email(tenant_id, email)
        if user is None:
            return None
        token = self.issue_magic_link_token(tenant_id=tenant_id, email=email)
        return LoginLink(to_email=email, url=login_link(base_url, tenant_id, token))

    async def complete_login(
        self, token: str, *, expected_tenant_id: UUID | None = None, consume: bool = True
    ) -> AuthenticatedUser:
        """Verify a sign-in link. `consume=False` only checks it (the page that asks the
        user to confirm); the confirming request spends it."""
        tenant_id, email, issued_at = self._open_magic_link_token(token)
        if expected_tenant_id is not None and tenant_id != expected_tenant_id:
            raise InvalidMagicLink("magic link does not match this tenant")
        async with self._users(tenant_id) as users:
            user = await users.get_by_email(tenant_id, email)
            if user is None:
                raise InvalidMagicLink("no account for this email in this tenant")
            if consume:
                spent = not await users.consume_login(
                    tenant_id, user.id, issued_at=issued_at, now=datetime.now(UTC)
                )
            else:
                spent = user.last_login_at is not None and user.last_login_at >= issued_at
            if spent:
                raise InvalidMagicLink("magic link was already used")
        return AuthenticatedUser(tenant_id, user.id, user.email, user.role)

    async def authenticate_session(self, cookie: str) -> AuthenticatedUser:
        tenant_id, user_id, email = self.verify_session_cookie(cookie)
        async with self._users(tenant_id) as users:
            user = await users.get_by_id(tenant_id, user_id)
        if user is None or user.email != email:
            raise InvalidSession("account no longer active")
        return AuthenticatedUser(tenant_id, user.id, user.email, user.role)

    # --- signed tokens (pure) -------------------------------------------------------

    def issue_magic_link_token(self, *, tenant_id: UUID, email: str) -> str:
        payload = {"tenant_id": str(tenant_id), "email": normalize_email(email)}
        return str(self._magic_link_serializer.dumps(payload))

    def _open_magic_link_token(self, token: str) -> tuple[UUID, str, datetime]:
        try:
            payload, issued_at = self._magic_link_serializer.loads(
                token, max_age=MAGIC_LINK_MAX_AGE_SECONDS, return_timestamp=True
            )
        except SignatureExpired as exc:
            raise InvalidMagicLink("magic link has expired") from exc
        except BadSignature as exc:
            raise InvalidMagicLink("magic link is invalid") from exc
        return UUID(payload["tenant_id"]), str(payload["email"]), issued_at

    def issue_session_cookie(self, *, tenant_id: UUID, user_id: UUID, email: str) -> str:
        payload = {"tenant_id": str(tenant_id), "user_id": str(user_id), "email": email}
        return str(self._session_serializer.dumps(payload))

    def verify_session_cookie(self, token: str) -> tuple[UUID, UUID, str]:
        try:
            payload = self._session_serializer.loads(token, max_age=SESSION_MAX_AGE_SECONDS)
        except SignatureExpired as exc:
            raise InvalidSession("session has expired") from exc
        except BadSignature as exc:
            raise InvalidSession("session is invalid") from exc
        return UUID(payload["tenant_id"]), UUID(payload["user_id"]), str(payload["email"])
