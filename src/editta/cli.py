"""`editta` command-line entrypoint.

  editta analyze manuscript.(docx|pdf) -o report.docx   run the pipeline locally
  editta create-tenant --name NAME --admin-email EMAIL  provision a tenant + first admin
  editta add-user --tenant ID --email EMAIL [--role R]  operator: add/restore a user
  editta remove-user --tenant ID --email EMAIL          operator: remove a user, end sessions
  editta grant-credits --tenant ID --credits N          operator: credits without Stripe

Access is invite-only (services/accounts.py): nobody can sign in to a tenant until an
account exists, so a new tenant's first admin is created here, by an operator, never
over HTTP. Admins then invite others via POST /auth/invite.
"""

import argparse
import asyncio
import json
import os
import sys
from collections.abc import AsyncIterator, Awaitable, Callable, Collection
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from dotenv import load_dotenv
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from editta.adapters.export.docx_builder import ReportDocxBuilder
from editta.adapters.llm import build_llm_client
from editta.adapters.persistence.repositories import (
    AnalysisJobRepository,
    CreditLedgerRepository,
    ReportRepository,
    TenantRepository,
    UserRepository,
)
from editta.adapters.persistence.uow import UnitOfWork
from editta.domain.errors import EdittaError
from editta.domain.job_view import job_view, lease_status
from editta.services.accounts import AccountService
from editta.services.pipeline import run_pipeline

DEFAULT_COST_CEILING_USD = 6.0


def main() -> None:
    parser = argparse.ArgumentParser(prog="editta")
    subparsers = parser.add_subparsers(dest="command", required=True)

    analyze = subparsers.add_parser("analyze", help="run editorial analysis on a manuscript")
    analyze.add_argument("manuscript", type=Path, help="path to a .docx or .pdf manuscript")
    analyze.add_argument(
        "-o", "--output", type=Path, required=True, help="path to write the .docx report"
    )
    analyze.add_argument(
        "--cost-ceiling",
        type=float,
        default=DEFAULT_COST_CEILING_USD,
        help="abort if projected cost exceeds this many USD",
    )

    create_tenant = subparsers.add_parser(
        "create-tenant", help="create a tenant and its first admin user"
    )
    create_tenant.add_argument("--name", required=True)
    create_tenant.add_argument("--admin-email", required=True)

    add_user = subparsers.add_parser("add-user", help="operator: add a user to a tenant")
    add_user.add_argument("--tenant", required=True, type=UUID)
    add_user.add_argument("--email", required=True)
    add_user.add_argument("--role", choices=("admin", "editor"), default="editor")

    remove_user = subparsers.add_parser(
        "remove-user", help="operator: remove a user from a tenant and end their sessions"
    )
    remove_user.add_argument("--tenant", required=True, type=UUID)
    remove_user.add_argument("--email", required=True)

    grant = subparsers.add_parser(
        "grant-credits", help="operator: give (or, negative, take back) credits outside Stripe"
    )
    grant.add_argument("--tenant", required=True, type=UUID)
    grant.add_argument("--credits", required=True, type=int, help="negative after a refund")

    jobs = subparsers.add_parser(
        "jobs", help="operator: list a tenant's jobs with their phase and lease (read-only)"
    )
    jobs.add_argument("--tenant", required=True, type=UUID)
    jobs.add_argument("--json", action="store_true", help="one JSON object per line")

    # Same file and precedence as Settings: ./.env, and the real environment wins.
    load_dotenv(".env")
    args = parser.parse_args()
    commands = {
        "analyze": _analyze,
        "create-tenant": _create_tenant,
        "add-user": _add_user,
        "remove-user": _remove_user,
        "grant-credits": _grant_credits,
        "jobs": _jobs,
    }
    try:
        commands[args.command](args)
    except EdittaError as exc:
        print(f"{args.command} failed: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc


def _require_env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        print(f"{name} is not set", file=sys.stderr)
        raise SystemExit(1)
    return value


def _analyze(args: argparse.Namespace) -> None:
    anthropic_key = os.environ.get("EDITTA_ANTHROPIC_API_KEY")
    openrouter_key = os.environ.get("EDITTA_OPENROUTER_API_KEY")
    if not (anthropic_key or openrouter_key):
        print("set EDITTA_OPENROUTER_API_KEY or EDITTA_ANTHROPIC_API_KEY", file=sys.stderr)
        raise SystemExit(1)
    try:
        manuscript_bytes = args.manuscript.read_bytes()
    except OSError as exc:
        print(f"failed to read {args.manuscript}: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc

    report = asyncio.run(
        run_pipeline(
            manuscript_bytes=manuscript_bytes,
            filename=args.manuscript.name,
            llm=build_llm_client(
                anthropic_api_key=anthropic_key, openrouter_api_key=openrouter_key
            ),
            cost_ceiling_usd=args.cost_ceiling,
        )
    )
    args.output.write_bytes(ReportDocxBuilder(report).build())
    pass_findings = sum(len(r.findings) for r in report.pass_results)
    reported = sum(len(section.findings) for section in report.synthesis.sections)
    print(
        f"report written to {args.output} "
        f"({reported} findings reported, from {pass_findings} anchored pass findings)"
    )


def _create_tenant(args: argparse.Namespace) -> None:
    admin = asyncio.run(
        _with_accounts(
            lambda accounts: accounts.bootstrap_tenant(name=args.name, admin_email=args.admin_email)
        )
    )
    print(f"tenant {admin.tenant_id} created")
    print(f"admin {admin.email} can sign in at /t/{admin.tenant_id}/login")


def _add_user(args: argparse.Namespace) -> None:
    user = asyncio.run(
        _with_accounts(
            lambda accounts: accounts.provision_user(
                tenant_id=args.tenant, email=args.email, role=args.role
            )
        )
    )
    if user.role != args.role:
        raise EdittaError(
            f"{user.email} already exists as {user.role}, and the role was not changed; "
            f"to change it, run remove-user and then add-user"
        )
    print(f"{user.email} added to tenant {user.tenant_id} as {user.role}")


def _remove_user(args: argparse.Namespace) -> None:
    email = asyncio.run(
        _with_accounts(
            lambda accounts: accounts.remove_user(tenant_id=args.tenant, email=args.email)
        )
    )
    print(f"{email} removed from tenant {args.tenant}; their sessions have ended")


def _grant_credits(args: argparse.Namespace) -> None:
    async def run() -> int:
        engine = create_async_engine(_require_env("EDITTA_DATABASE_URL"))
        try:
            uow = UnitOfWork(async_sessionmaker(engine, expire_on_commit=False))
            return await grant_credits(uow, args.tenant, args.credits)
        finally:
            await engine.dispose()

    balance = asyncio.run(run())
    print(f"{args.credits:+} credits for tenant {args.tenant}; balance is now {balance}")


async def grant_credits(uow: UnitOfWork, tenant_id: UUID, credits: int) -> int:
    """Credits without a payment (a pilot, a goodwill top-up), or negative to take them
    back (a Stripe refund or dispute: those events are not handled). Returns the new
    balance, which may go below zero: uploads then wait until it is positive again.
    Recorded as a `purchase` with no Stripe reference and a `grant:` key."""
    if credits == 0:
        raise EdittaError("--credits must not be 0")
    async with uow.begin(tenant_id) as session:
        if await TenantRepository(session).get_by_id(tenant_id) is None:
            raise EdittaError(f"tenant {tenant_id} not found")
        ledger = CreditLedgerRepository(session)
        await ledger.append_once(
            tenant_id=tenant_id,
            delta=credits,
            reason="purchase",
            idempotency_key=f"grant:{uuid4()}",
        )
        return await ledger.balance(tenant_id)


def _jobs(args: argparse.Namespace) -> None:
    async def run() -> list[dict[str, object]]:
        engine = create_async_engine(_require_env("EDITTA_DATABASE_URL"))
        try:
            uow = UnitOfWork(async_sessionmaker(engine, expire_on_commit=False))
            async with uow.begin(args.tenant) as session:
                job_list = await AnalysisJobRepository(session).list_for_tenant(args.tenant)
                kinds = await ReportRepository(session).kinds_by_job([j.id for j in job_list])
        finally:
            await engine.dispose()
        now = datetime.now(UTC)
        return [job_row(j, kinds.get(j.id, set()), now) for j in job_list]

    for row in asyncio.run(run()):
        if args.json:
            print(json.dumps(row))
        else:
            print(
                f"{row['job_id']}  {row['phase']:<13} {row['state']:<12} "
                f"attempt {row['attempt']}  lease {row['lease']}"
                + (f"  — {row['error']}" if row["error"] else "")
            )


def job_row(job: Any, kinds: Collection[str], now: datetime) -> dict[str, object]:
    """One job as the dashboard sees it (domain/job_view.py) plus what only an operator
    needs: the raw state, the attempt count and who may claim it next."""
    view = job_view(job.state, job.error, job.failure_kind, kinds)
    return {
        "job_id": str(job.id),
        "phase": view.phase.value,
        "state": job.state,
        "attempt": job.attempt,
        "lease": lease_status(job.lease_owner, job.lease_expires_at, now).value,
        "error": job.error,
        "artifacts": [k.value for k in view.artifacts],
    }


async def _with_accounts[R](action: Callable[[AccountService], Awaitable[R]]) -> R:
    """Wire an AccountService to the database for one operator command."""

    engine = create_async_engine(_require_env("EDITTA_DATABASE_URL"))
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    uow = UnitOfWork(sessions)

    @asynccontextmanager
    async def users(tenant_id: UUID) -> AsyncIterator[UserRepository]:
        async with uow.begin(tenant_id) as session:
            yield UserRepository(session)

    @asynccontextmanager
    async def tenants() -> AsyncIterator[TenantRepository]:
        async with sessions() as session, session.begin():
            yield TenantRepository(session)

    accounts = AccountService(
        users=users,
        tenants=tenants,
        # Operator commands issue no tokens; the secret only has to be non-empty.
        session_secret=os.environ.get("EDITTA_SESSION_SECRET", "unused-by-operator-commands"),
    )
    try:
        return await action(accounts)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    main()
