"""Tenant-scoped repositories. Every method takes tenant_id explicitly — defense in
depth alongside RLS: adapters/persistence/uow.py sets the RLS session context too,
belt and suspenders, not either/or.
"""

from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from editta.adapters.persistence.tables import (
    AnalysisJob,
    AuditEvent,
    CreditLedger,
    Manuscript,
    PassResult,
    Report,
    Tenant,
    User,
)
from editta.domain.artifacts import ArtifactKind
from editta.domain.errors import EdittaError, IllegalJobTransition, LeaseLost
from editta.domain.states import ALLOWED_FROM, JobState

MANUSCRIPT_PURGED = "purged"


class TenantRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(self, *, name: str) -> Tenant:
        tenant = Tenant(id=uuid4(), name=name)
        self._session.add(tenant)
        await self._session.flush()
        return tenant

    async def get_by_id(self, tenant_id: UUID) -> Tenant | None:
        return await self._session.get(Tenant, tenant_id)

    async def lock(self, tenant_id: UUID) -> bool:
        """Row-lock the tenant until the transaction ends.

        Serializes balance check-and-reserve per tenant: without it, two concurrent
        uploads could both see a balance of 1 and both reserve. Returns False if the
        tenant does not exist.

        FOR NO KEY UPDATE, not FOR UPDATE: it still conflicts with itself (so uploads
        serialize) but not with the FOR KEY SHARE locks that foreign-key checks take —
        a plain FOR UPDATE made every insert referencing the tenant (Stripe credits,
        refunds, audit events) wait for the upload holding it."""
        stmt = select(Tenant.id).where(Tenant.id == tenant_id).with_for_update(key_share=True)
        return (await self._session.execute(stmt)).first() is not None


class UserRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(self, *, tenant_id: UUID, email: str, role: str = "editor") -> User:
        """Idempotent on (tenant_id, email): two concurrent invites of one address both
        succeed and return the same user. ON CONFLICT DO NOTHING for the reason given in
        CreditLedgerRepository.append_once: a caught IntegrityError aborts the transaction."""
        await self._session.execute(
            pg_insert(User)
            .values(id=uuid4(), tenant_id=tenant_id, email=email, role=role)
            .on_conflict_do_nothing(index_elements=[User.tenant_id, User.email])
        )
        user = await self.get_by_email(tenant_id, email)
        if user is None:  # unreachable: inserted here, or by the transaction we raced
            raise EdittaError("user missing right after insert")
        return user

    async def get_by_email(self, tenant_id: UUID, email: str) -> User | None:
        stmt = select(User).where(User.tenant_id == tenant_id, User.email == email)
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def get_by_id(self, tenant_id: UUID, user_id: UUID) -> User | None:
        stmt = select(User).where(User.tenant_id == tenant_id, User.id == user_id)
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def consume_login(
        self, tenant_id: UUID, user_id: UUID, *, issued_at: datetime, now: datetime
    ) -> bool:
        """Spend a sign-in link: True only for the first use of a link issued after the
        user's previous sign-in. One conditional UPDATE, so two concurrent confirmations
        of the same link race on it and the loser matches no row."""
        result = await self._session.execute(
            update(User)
            .where(
                User.tenant_id == tenant_id,
                User.id == user_id,
                or_(User.last_login_at.is_(None), User.last_login_at < issued_at),
            )
            .values(last_login_at=now)
        )
        updated: int = result.rowcount  # type: ignore[attr-defined]
        return updated == 1

    async def delete(self, tenant_id: UUID, email: str) -> bool:
        """True if the user existed. No other table references users."""
        result = await self._session.execute(
            delete(User).where(User.tenant_id == tenant_id, User.email == email)
        )
        deleted: int = result.rowcount  # type: ignore[attr-defined]
        return deleted == 1


class ManuscriptRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(
        self, *, tenant_id: UUID, title: str, blob_key: str, retention_until: datetime
    ) -> Manuscript:
        manuscript = Manuscript(
            id=uuid4(),
            tenant_id=tenant_id,
            title=title,
            blob_key=blob_key,
            retention_until=retention_until,
        )
        self._session.add(manuscript)
        await self._session.flush()
        return manuscript

    async def get_by_id(self, tenant_id: UUID, manuscript_id: UUID) -> Manuscript | None:
        stmt = select(Manuscript).where(
            Manuscript.tenant_id == tenant_id, Manuscript.id == manuscript_id
        )
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def titles(self, tenant_id: UUID, manuscript_ids: list[UUID]) -> dict[UUID, str]:
        """File names for the dashboard's job list, one query for the whole page."""
        if not manuscript_ids:
            return {}
        stmt = select(Manuscript.id, Manuscript.title).where(
            Manuscript.tenant_id == tenant_id, Manuscript.id.in_(manuscript_ids)
        )
        return {row.id: row.title for row in (await self._session.execute(stmt)).all()}

    async def list_expired(self, before: datetime) -> list[Manuscript]:
        # Retention sweep is a platform-level job, not tenant-scoped by design (it runs
        # on the BYPASSRLS worker role). Already-purged manuscripts are done.
        stmt = select(Manuscript).where(
            Manuscript.retention_until < before, Manuscript.status != MANUSCRIPT_PURGED
        )
        return list((await self._session.execute(stmt)).scalars().all())

    async def mark_purged(self, tenant_id: UUID, manuscript_id: UUID) -> None:
        """Content is gone; the row stays, because jobs and reports reference it."""
        await self._session.execute(
            update(Manuscript)
            .where(Manuscript.tenant_id == tenant_id, Manuscript.id == manuscript_id)
            .values(status=MANUSCRIPT_PURGED, blob_key="")
        )


class AnalysisJobRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(self, *, tenant_id: UUID, manuscript_id: UUID) -> AnalysisJob:
        job = AnalysisJob(id=uuid4(), tenant_id=tenant_id, manuscript_id=manuscript_id)
        self._session.add(job)
        await self._session.flush()
        return job

    async def get_by_id(self, tenant_id: UUID, job_id: UUID) -> AnalysisJob | None:
        stmt = select(AnalysisJob).where(
            AnalysisJob.tenant_id == tenant_id, AnalysisJob.id == job_id
        )
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def list_ids_for_manuscript(self, tenant_id: UUID, manuscript_id: UUID) -> list[UUID]:
        stmt = select(AnalysisJob.id).where(
            AnalysisJob.tenant_id == tenant_id, AnalysisJob.manuscript_id == manuscript_id
        )
        return list((await self._session.execute(stmt)).scalars().all())

    async def list_for_tenant(self, tenant_id: UUID, *, limit: int = 50) -> list[AnalysisJob]:
        stmt = (
            select(AnalysisJob)
            .where(AnalysisJob.tenant_id == tenant_id)
            .order_by(AnalysisJob.created_at.desc())
            .limit(limit)
        )
        return list((await self._session.execute(stmt)).scalars().all())

    async def set_state_if_owned(
        self,
        tenant_id: UUID,
        job_id: UUID,
        *,
        lease_owner: str,
        state: JobState,
        error: str | None = None,
        failure_kind: str | None = None,
    ) -> None:
        """Fenced state write for the job runner: applies only while `lease_owner` still
        holds the job, and only from a state `ALLOWED_FROM` permits. Raises LeaseLost
        otherwise — a worker whose lease expired must not overwrite the state of a job
        another worker has since claimed (e.g. turn a COMPLETED job back into DEAD and
        refund it) — or IllegalJobTransition when it holds the lease but the move is
        forbidden (nothing leaves COMPLETED or DEAD)."""
        result = await self._session.execute(
            update(AnalysisJob)
            .where(
                AnalysisJob.tenant_id == tenant_id,
                AnalysisJob.id == job_id,
                AnalysisJob.lease_owner == lease_owner,
                AnalysisJob.state.in_([s.value for s in ALLOWED_FROM[state]]),
            )
            .values(state=state.value, error=error, failure_kind=failure_kind)
        )
        if result.rowcount == 1:  # type: ignore[attr-defined]
            return
        # Failure path only: one read so the log tells a lost lease from a bad transition.
        current = (
            await self._session.execute(
                select(AnalysisJob.state).where(
                    AnalysisJob.tenant_id == tenant_id,
                    AnalysisJob.id == job_id,
                    AnalysisJob.lease_owner == lease_owner,
                )
            )
        ).scalar_one_or_none()
        if current is not None:
            raise IllegalJobTransition(f"job {job_id}: {current} -> {state.value} is not allowed")
        raise LeaseLost(f"worker {lease_owner} no longer holds job {job_id}")

    async def record_usage(
        self,
        tenant_id: UUID,
        job_id: UUID,
        *,
        input_tokens: int,
        output_tokens: int,
        cache_read_tokens: int,
    ) -> None:
        """Adds to the job's token counters in the database, not in Python: passes on
        different models checkpoint concurrently in separate transactions, and a read,
        add, write-back lets one overwrite the other."""
        result = await self._session.execute(
            update(AnalysisJob)
            .where(AnalysisJob.tenant_id == tenant_id, AnalysisJob.id == job_id)
            .values(
                cost_input_tokens=AnalysisJob.cost_input_tokens + input_tokens,
                cost_output_tokens=AnalysisJob.cost_output_tokens + output_tokens,
                cache_read_tokens=AnalysisJob.cache_read_tokens + cache_read_tokens,
            )
        )
        if result.rowcount != 1:  # type: ignore[attr-defined]
            raise LookupError(f"job {job_id} not found for tenant {tenant_id}")


class PassResultRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def upsert(
        self, *, job_id: UUID, pass_name: str, blob_key: str, model: str, usage: dict[str, Any]
    ) -> PassResult:
        stmt = select(PassResult).where(
            PassResult.job_id == job_id, PassResult.pass_name == pass_name
        )
        existing = (await self._session.execute(stmt)).scalar_one_or_none()
        if existing is not None:
            existing.blob_key = blob_key
            existing.model = model
            existing.usage = usage
            await self._session.flush()
            return existing
        result = PassResult(
            id=uuid4(),
            job_id=job_id,
            pass_name=pass_name,
            blob_key=blob_key,
            model=model,
            usage=usage,
        )
        self._session.add(result)
        await self._session.flush()
        return result

    async def delete_for_jobs(self, job_ids: list[UUID]) -> None:
        if job_ids:
            await self._session.execute(delete(PassResult).where(PassResult.job_id.in_(job_ids)))

    async def list_for_job(self, job_id: UUID) -> list[PassResult]:
        stmt = select(PassResult).where(PassResult.job_id == job_id)
        return list((await self._session.execute(stmt)).scalars().all())


class ReportRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(self, *, job_id: UUID, kind: ArtifactKind, blob_key: str) -> None:
        """Idempotent on (job_id, kind): an export retried after a crash re-points the
        existing row at the freshly written blob instead of violating the constraint."""
        stmt = pg_insert(Report).values(
            id=uuid4(), job_id=job_id, kind=kind.value, blob_key=blob_key
        )
        await self._session.execute(
            stmt.on_conflict_do_update(
                index_elements=[Report.job_id, Report.kind],
                set_={"blob_key": stmt.excluded.blob_key},
            )
        )

    async def get(self, job_id: UUID, kind: ArtifactKind) -> Report | None:
        stmt = select(Report).where(Report.job_id == job_id, Report.kind == kind.value)
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def kinds_by_job(self, job_ids: list[UUID]) -> dict[UUID, set[str]]:
        """Which files each job has, for the dashboard's download links."""
        found: dict[UUID, set[str]] = {}
        if job_ids:
            stmt = select(Report.job_id, Report.kind).where(Report.job_id.in_(job_ids))
            for job_id, kind in (await self._session.execute(stmt)).all():
                found.setdefault(job_id, set()).add(kind)
        return found

    async def delete_for_jobs(self, job_ids: list[UUID]) -> None:
        if job_ids:
            await self._session.execute(delete(Report).where(Report.job_id.in_(job_ids)))


class CreditLedgerRepository:
    """Append-only. Balance is always derived, never stored/updated directly."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def append_once(
        self,
        *,
        tenant_id: UUID,
        delta: int,
        reason: str,
        idempotency_key: str,
        job_id: UUID | None = None,
        stripe_ref: str | None = None,
    ) -> bool:
        """Append unless an entry with this idempotency_key exists. Returns True if
        this call appended.

        INSERT ... ON CONFLICT DO NOTHING rather than catching IntegrityError: in
        Postgres a unique violation aborts the *whole* transaction, so a caught
        IntegrityError leaves the session unusable and its commit fails — which made
        webhook replays and job retries error out instead of being no-ops.
        """
        result = await self._session.execute(
            pg_insert(CreditLedger)
            .values(
                id=uuid4(),
                tenant_id=tenant_id,
                delta=delta,
                reason=reason,
                job_id=job_id,
                stripe_ref=stripe_ref,
                idempotency_key=idempotency_key,
            )
            .on_conflict_do_nothing(index_elements=[CreditLedger.idempotency_key])
            .returning(CreditLedger.id)
        )
        return result.scalar_one_or_none() is not None

    async def has_purchase(self, stripe_ref: str) -> bool:
        stmt = select(CreditLedger.id).where(
            CreditLedger.stripe_ref == stripe_ref, CreditLedger.reason == "purchase"
        )
        return (await self._session.execute(stmt.limit(1))).first() is not None

    async def entry_delta(self, idempotency_key: str) -> int | None:
        stmt = select(CreditLedger.delta).where(CreditLedger.idempotency_key == idempotency_key)
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def balance(self, tenant_id: UUID) -> int:
        stmt = select(func.coalesce(func.sum(CreditLedger.delta), 0)).where(
            CreditLedger.tenant_id == tenant_id
        )
        return int((await self._session.execute(stmt)).scalar_one())


class AuditEventRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def append(self, *, tenant_id: UUID, actor: str, action: str, subject: str) -> AuditEvent:
        event = AuditEvent(
            id=uuid4(), tenant_id=tenant_id, actor=actor, action=action, subject=subject
        )
        self._session.add(event)
        await self._session.flush()
        return event
