"""Job lifecycle: checkpointed pipeline execution, credit reserve/refund, retry policy.

Transaction design (the reason this module looks the way it does)
-----------------------------------------------------------------
Each step commits in its *own* short Unit of Work, and no LLM call ever runs inside an
open transaction. Running a whole job in one transaction (the previous design) meant:
  * a failure rolled back the FAILED state, the refund *and* every pass checkpoint,
    leaving the job claimable with nothing recorded — re-run and re-billed, forever;
  * the UI saw no progress, and each job pinned a pooled DB connection for minutes.

Now, per step: transition state -> commit; checkpoint each pass the moment it
finishes -> commit; on failure, record the policy's decision (retry with backoff, or
DEAD + refund) atomically -> commit. A retried job resumes from its checkpoints.

Cost: the usage of failed-but-billed LLM calls is recorded as they fail
(`_RecordFailedSpend`); a cut-off answer is not retried.

Credits: reserved at upload (services/uploads.py), refunded only when the job dies.
The runner never reserves; it only refunds against the reservation the ledger holds.

Fencing: every job-state write is conditional on this run's `lease_owner` still
holding the job (`set_state_if_owned`). If the lease was lost — the worker stalled
past expiry and another worker claimed the job — the write raises LeaseLost, the
step's transaction rolls back, and this run abandons the job without recording or
refunding anything; the new owner's outcome is the one that counts.
"""

import asyncio
import json
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import Any, TypeVar
from uuid import UUID

import structlog
from pydantic import BaseModel

from editta.adapters.export.annotated_docx import AnnotatedManuscriptExporter
from editta.adapters.export.docx_builder import ReportExporter
from editta.adapters.parsing import parse_manuscript
from editta.adapters.persistence.repositories import (
    AnalysisJobRepository,
    CreditLedgerRepository,
    ManuscriptRepository,
    PassResultRepository,
    ReportRepository,
)
from editta.domain.artifacts import ArtifactKind, ExportContext, artifact_blob_key
from editta.domain.credits import refund_key, reservation_key
from editta.domain.errors import (
    BudgetExceeded,
    EdittaError,
    LeaseLost,
    LLMError,
    LLMTimeout,
    ParseError,
)
from editta.domain.models import (
    CachePolicy,
    ClaimedJob,
    Finding,
    JobOutcome,
    LLMResult,
    LLMUsage,
    PassResult,
    PromptParts,
    SynthesisReport,
)
from editta.domain.ports import ArtifactExporter, BlobStore, LLMClient, single_chunk
from editta.domain.states import (
    CUSTOMER_FAILURE,
    JobState,
    attempts_exhausted,
    decide_after_failure,
)
from editta.services.analysis import ANALYSIS_PASSES, preflight, run_passes, run_synthesis

logger = structlog.get_logger(__name__)

T = TypeVar("T", bound=BaseModel)


class _RecordFailedSpend:
    """LLMClient decorator. A call that fails after the model answered (cut off, wrong
    shape) is still billed, so its usage is recorded before the error propagates.
    Successful calls are recorded with their checkpoint, so nothing is counted twice."""

    def __init__(self, inner: LLMClient, record: Callable[[LLMUsage], Awaitable[None]]) -> None:
        self._inner = inner
        self._record = record

    async def count_tokens(self, parts: PromptParts, *, model: str) -> int:
        return await self._inner.count_tokens(parts, model=model)

    async def analyze(
        self,
        parts: PromptParts,
        schema: type[T],
        *,
        cache: CachePolicy,
        effort: str,
        model: str,
        fallbacks: tuple[str, ...] = (),
    ) -> LLMResult[T]:
        try:
            return await self._inner.analyze(
                parts, schema, cache=cache, effort=effort, model=model, fallbacks=fallbacks
            )
        except LLMError as exc:
            if exc.usage is not None:
                await self._record(exc.usage)
            raise


@dataclass(frozen=True, slots=True)
class JobRepositories:
    """Repositories bound to one transaction."""

    jobs: AnalysisJobRepository
    manuscripts: ManuscriptRepository
    pass_results: PassResultRepository
    reports: ReportRepository
    ledger: CreditLedgerRepository


# Opens one tenant-scoped transaction; commits on clean exit, rolls back on error.
JobUnitOfWork = Callable[[], AbstractAsyncContextManager[JobRepositories]]


SYNTHESIS_CHECKPOINT = "synthesis"
# Far past any honest 25 MB manuscript; a hostile file must not hold the worker forever.
PARSE_TIMEOUT_SECONDS = 120.0
# Exporters build files from the model's output and, later, re-open the author's own file.
EXPORT_TIMEOUT_SECONDS = 120.0
# The model phases. Each request has its own limit in the adapter; these bound the whole
# phase, so a provider that keeps answering slowly cannot hold the lease for hours.
ANALYSIS_TIMEOUT_SECONDS = 1800.0
SYNTHESIS_TIMEOUT_SECONDS = 900.0
DEFAULT_EXPORTERS: tuple[ArtifactExporter, ...] = (
    ReportExporter(),
    AnnotatedManuscriptExporter(),
)


def _pass_checkpoint_key(job_id: UUID, pass_name: str) -> str:
    return f"jobs/{job_id}/passes/{pass_name}.json"


def _error_message(exc: BaseException) -> str:
    # Domain errors carry deliberate, content-free messages. Anything else is a bug:
    # record only the type, since arbitrary exception text could quote the manuscript
    # (PLAN.md §5: no manuscript text in errors).
    if isinstance(exc, EdittaError):
        return str(exc)
    return f"internal error ({type(exc).__name__})"


async def _within[R](seconds: float, phase: str, work: Awaitable[R]) -> R:
    try:
        return await asyncio.wait_for(work, timeout=seconds)
    except TimeoutError as exc:
        raise LLMTimeout(f"{phase} took longer than {seconds:.0f}s") from exc


class JobRunner:
    """One `run()` per claimed job. All I/O is injected — no globals."""

    def __init__(
        self,
        *,
        uow: JobUnitOfWork,
        blobs: BlobStore,
        llm: LLMClient,
        cost_ceiling_usd: float,
        exporters: tuple[ArtifactExporter, ...] = DEFAULT_EXPORTERS,
        analysis_timeout_seconds: float = ANALYSIS_TIMEOUT_SECONDS,
        synthesis_timeout_seconds: float = SYNTHESIS_TIMEOUT_SECONDS,
    ) -> None:
        self._uow = uow
        self._blobs = blobs
        self._llm = llm
        self._cost_ceiling_usd = cost_ceiling_usd
        self._exporters = exporters
        self._analysis_timeout = analysis_timeout_seconds
        self._synthesis_timeout = synthesis_timeout_seconds

    async def run(self, job: ClaimedJob) -> JobOutcome:
        # Every log line written while this job runs carries who and which attempt.
        with structlog.contextvars.bound_contextvars(
            job_id=str(job.job_id), tenant_id=str(job.tenant_id), attempt=job.attempt
        ):
            return await self._run(job)

    async def _run(self, job: ClaimedJob) -> JobOutcome:
        if attempts_exhausted(job.attempt):
            # Earlier attempts ended without recording anything (crash, OOM, lost
            # lease) — the claim counted them anyway. Stop instead of looping forever.
            return await self._dead_letter(
                job, f"gave up after {job.attempt - 1} attempts that did not finish"
            )
        try:
            await self._execute(job)
        except LeaseLost as exc:
            return self._abandon(job, exc)
        except Exception as exc:  # classified, recorded and returned — never swallowed
            try:
                return await self._handle_failure(job, exc)
            except LeaseLost as lost:
                return self._abandon(job, lost)
        return JobOutcome.completed()

    # --- happy path -------------------------------------------------------------

    async def _set_state(self, repos: JobRepositories, job: ClaimedJob, state: JobState) -> None:
        await repos.jobs.set_state_if_owned(
            job.tenant_id, job.job_id, lease_owner=job.lease_owner, state=state
        )

    async def _record_usage(self, job: ClaimedJob, usage: LLMUsage) -> None:
        # Bookkeeping must not change the job's fate: log a failed write, keep the error.
        try:
            async with self._uow() as repos:
                await repos.jobs.record_usage(
                    job.tenant_id,
                    job.job_id,
                    input_tokens=usage.input_tokens,
                    output_tokens=usage.output_tokens,
                    cache_read_tokens=usage.cache_read_tokens,
                )
        except Exception:
            logger.exception("worker.failed_spend_unrecorded")

    async def _execute(self, job: ClaimedJob) -> None:
        llm = _RecordFailedSpend(self._llm, lambda usage: self._record_usage(job, usage))
        async with self._uow() as repos:
            await self._set_state(repos, job, JobState.PARSING)
            record = await repos.manuscripts.get_by_id(job.tenant_id, job.manuscript_id)
            if record is None:
                raise EdittaError(f"manuscript {job.manuscript_id} not found")
            if not record.blob_key:  # purged by retention (services/retention.py)
                raise EdittaError("manuscript content was deleted by the retention policy")
            blob_key, title = record.blob_key, record.title

        data = b"".join([chunk async for chunk in self._blobs.get(blob_key)])
        # CPU-bound and attacker-influenced (a crafted PDF can take minutes): off the
        # event loop, so heartbeats keep the lease alive while it runs -- and bounded. A
        # thread cannot be cancelled: after a timeout it finishes in the background and
        # its result is dropped.
        # shortcut: a hostile file that never finishes keeps its thread busy, up to one per
        # attempt (3). The default pool is ~5 threads on one CPU and exports share it, so a
        # few such uploads would starve the worker. Parse in a killable child process if
        # that is ever seen (the ops check's "oldest claimable job" alarm would show it).
        try:
            manuscript = await asyncio.wait_for(
                asyncio.to_thread(parse_manuscript, data, title), timeout=PARSE_TIMEOUT_SECONDS
            )
        except TimeoutError as exc:
            raise ParseError("manuscript took too long to parse") from exc

        async with self._uow() as repos:
            await self._set_state(repos, job, JobState.ANALYZING)
            done = {r.pass_name for r in await repos.pass_results.list_for_job(job.job_id)}

        missing = [p for p in ANALYSIS_PASSES if p.name not in done]
        synthesis_done = SYNTHESIS_CHECKPOINT in done
        if missing or not synthesis_done:
            await preflight(
                llm,
                manuscript,
                analysis_passes=missing,
                include_synthesis=not synthesis_done,
                cost_ceiling_usd=self._cost_ceiling_usd,
            )

        async def checkpoint(result: PassResult) -> None:
            await self._checkpoint(job, result)

        await _within(
            self._analysis_timeout,
            "analysis",
            run_passes(missing, manuscript, llm, on_pass_completed=checkpoint),
        )
        async with self._uow() as repos:
            saved = {
                r.pass_name: (r.blob_key, r.usage, r.model)
                for r in await repos.pass_results.list_for_job(job.job_id)
            }
        pass_results = [
            await self._load_checkpoint(p.name, *saved[p.name]) for p in ANALYSIS_PASSES
        ]

        async with self._uow() as repos:
            await self._set_state(repos, job, JobState.SYNTHESIZING)
        if synthesis_done:
            synthesis = await self._load_synthesis(job.job_id)
        else:
            result = await _within(
                self._synthesis_timeout,
                "synthesis",
                run_synthesis(manuscript, pass_results, llm),
            )
            await self._checkpoint_synthesis(job, result)
            synthesis = result.output

        async with self._uow() as repos:
            await self._set_state(repos, job, JobState.EXPORTING)
        context = ExportContext(
            manuscript=manuscript,
            source=data,
            pass_results=tuple(pass_results),
            synthesis=synthesis,
        )
        artifacts = await self._export_artifacts(job.job_id, context)

        # Every artifact row + COMPLETED commit together: an artifact never exists for a
        # job that isn't complete, and a complete job always has all of them. Fenced: if
        # the lease was lost, the transaction rolls back and no row is created.
        async with self._uow() as repos:
            for kind, blob_key in artifacts:
                await repos.reports.create(job_id=job.job_id, kind=kind, blob_key=blob_key)
            await self._set_state(repos, job, JobState.COMPLETED)

    async def _checkpoint(self, job: ClaimedJob, result: PassResult) -> None:
        blob_key = _pass_checkpoint_key(job.job_id, result.pass_name)
        payload = json.dumps(
            [f.model_dump(mode="json") for f in result.findings], ensure_ascii=False
        ).encode("utf-8")
        # Blob first, then the row that points at it: a crash in between leaves an
        # orphan blob (harmless, overwritten on retry), never a row without its blob.
        await self._blobs.put(blob_key, single_chunk(payload))
        async with self._uow() as repos:
            await repos.pass_results.upsert(
                job_id=job.job_id,
                pass_name=result.pass_name,
                blob_key=blob_key,
                model=result.model,
                usage=result.usage.model_dump(mode="json"),
            )
            await repos.jobs.record_usage(
                job.tenant_id,
                job.job_id,
                input_tokens=result.usage.input_tokens,
                output_tokens=result.usage.output_tokens,
                cache_read_tokens=result.usage.cache_read_tokens,
            )

    async def _checkpoint_synthesis(
        self, job: ClaimedJob, result: LLMResult[SynthesisReport]
    ) -> None:
        """Synthesis is the most expensive call (uncached manuscript); checkpointing it
        means an export or commit failure never pays for it twice. Its cost is counted
        with the job's like every pass's."""
        blob_key = _pass_checkpoint_key(job.job_id, SYNTHESIS_CHECKPOINT)
        payload = result.output.model_dump_json().encode("utf-8")
        await self._blobs.put(blob_key, single_chunk(payload))
        async with self._uow() as repos:
            await repos.pass_results.upsert(
                job_id=job.job_id,
                pass_name=SYNTHESIS_CHECKPOINT,
                blob_key=blob_key,
                model=result.model,
                usage=result.usage.model_dump(mode="json"),
            )
            await repos.jobs.record_usage(
                job.tenant_id,
                job.job_id,
                input_tokens=result.usage.input_tokens,
                output_tokens=result.usage.output_tokens,
                cache_read_tokens=result.usage.cache_read_tokens,
            )

    async def _load_synthesis(self, job_id: UUID) -> SynthesisReport:
        blob_key = _pass_checkpoint_key(job_id, SYNTHESIS_CHECKPOINT)
        raw = b"".join([chunk async for chunk in self._blobs.get(blob_key)])
        return SynthesisReport.model_validate_json(raw)

    async def _load_checkpoint(
        self, pass_name: str, blob_key: str, usage: dict[str, Any], model: str
    ) -> PassResult:
        raw = b"".join([chunk async for chunk in self._blobs.get(blob_key)])
        findings = [Finding.model_validate(f) for f in json.loads(raw)]
        return PassResult(
            pass_name=pass_name,
            findings=findings,
            usage=LLMUsage.model_validate(usage),
            model=model,
        )

    async def _export_artifacts(
        self, job_id: UUID, context: ExportContext
    ) -> list[tuple[ArtifactKind, str]]:
        """Build and store every file of the job; blobs first, rows are the caller's."""
        stored: list[tuple[ArtifactKind, str]] = []
        for exporter in self._exporters:
            try:
                data = await asyncio.wait_for(
                    asyncio.to_thread(exporter.build, context), timeout=EXPORT_TIMEOUT_SECONDS
                )
            except TimeoutError as exc:
                if exporter.kind is not ArtifactKind.REPORT:
                    # The report is what the customer paid for; a missing extra never costs it.
                    logger.warning("export.timed_out", kind=exporter.kind.value)
                    continue
                raise EdittaError(f"{exporter.kind.value} export took too long") from exc
            if data is None:  # does not apply to this job
                continue
            blob_key = artifact_blob_key(job_id, exporter.kind)
            await self._blobs.put(blob_key, single_chunk(data))
            stored.append((exporter.kind, blob_key))
        return stored

    # --- failure path -----------------------------------------------------------

    async def _handle_failure(self, job: ClaimedJob, exc: Exception) -> JobOutcome:
        retryable = exc.retryable if isinstance(exc, EdittaError) else True
        decision = decide_after_failure(attempts_made=job.attempt, retryable=retryable)
        error = _error_message(exc)
        if isinstance(exc, EdittaError):
            logger.warning("job.attempt_failed", error=error)
        else:
            logger.exception("job.attempt_crashed")

        if decision.retry_after_seconds is None:  # terminal: retrying cannot help
            # An unreadable file or an over-budget manuscript is the customer's input:
            # refunded, and not something the queue check should page anyone about.
            customer = isinstance(exc, ParseError | BudgetExceeded)
            return await self._dead_letter(job, error, customer_caused=customer)
        async with self._uow() as repos:
            await repos.jobs.set_state_if_owned(
                job.tenant_id,
                job.job_id,
                lease_owner=job.lease_owner,
                state=decision.next_state,
                error=error,
            )
        return JobOutcome.retry(error=error, after_seconds=decision.retry_after_seconds)

    async def _dead_letter(
        self, job: ClaimedJob, error: str, *, customer_caused: bool = False
    ) -> JobOutcome:
        # DEAD and the refund commit together, fenced: a worker that lost the job can
        # neither kill it nor refund it.
        async with self._uow() as repos:
            await repos.jobs.set_state_if_owned(
                job.tenant_id,
                job.job_id,
                lease_owner=job.lease_owner,
                state=JobState.DEAD,
                error=error,
                failure_kind=CUSTOMER_FAILURE if customer_caused else None,
            )
            # Refund exactly what was reserved: nothing if the job died before its
            # reservation committed (no minted credit), and the reserved amount — not
            # today's price — if the price changed since the upload.
            reserved = await repos.ledger.entry_delta(reservation_key(job.job_id))
            if reserved is not None and reserved < 0:
                await repos.ledger.append_once(
                    tenant_id=job.tenant_id,
                    delta=-reserved,
                    reason="refund",
                    idempotency_key=refund_key(job.job_id),
                    job_id=job.job_id,
                )
        return JobOutcome.dead(error=error)

    def _abandon(self, job: ClaimedJob, exc: LeaseLost) -> JobOutcome:
        logger.warning("job.lease_lost", worker=job.lease_owner)
        return JobOutcome.abandoned(error=str(exc))
