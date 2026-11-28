"""Durable certificate-receipt index keyed by oven asset.

Every execution batch keeps its receipts inside the result JSON of the run.
The archive room must find one oven across *all* signed batches, so this
module materialises an index of signed batches.

The index is generation based:

* a rebuild writes a fresh generation and never mutates the live one;
* the backfill is resumable (``cursor_run_id`` is committed per chunk) and
  idempotent (``receipt_index_runs`` marks absorbed batches), so an
  interrupted rebuild continues from its last committed chunk and a retried
  chunk never duplicates a receipt;
* signing a batch appends its receipts to the live generation *and* to every
  generation still being built, in the same transaction as the signature, so
  a new receipt is searchable immediately -- also while a rebuild runs;
* once the backfill is complete the finished generation is published with a
  single pointer update.  Search resolves the pointer in the same statement
  as the row read, so it always sees exactly one complete snapshot: the
  switch can neither lose nor duplicate a receipt.
"""

from time import time

from sqlalchemy import func, insert, select, text, update

from . import audit
from ..constants.job_state import JobState
from ..models.cases import cases
from ..models.receipts import index_pointer, receipt_index, receipt_index_generations, receipt_index_runs
from ..models.reviews import reviews
from ..models.runs import runs

BUILDING = "building"
READY = "ready"
ACTIVE = "active"
RETIRED = "retired"
CANCELLED = "cancelled"

OPEN = (BUILDING, READY)
POINTER = 1
CHUNK = 25
LOCK_KEY = 6115


class ReceiptError(Exception):
    """Domain error translated to an HTTP error by the transport layer."""

    status = 409


class NotFound(ReceiptError):
    status = 404


class Conflict(ReceiptError):
    status = 409


# ---------------------------------------------------------------------------
# Source projection
# ---------------------------------------------------------------------------

def signed_batches(db, after_run_id=0, target_run_id=None, limit=None):
    """Signed, successfully executed batches as run + review mappings."""
    query = (
        select(
            runs.c.id, runs.c.case_id, runs.c.result,
            cases.c.title.label("case_title"),
            reviews.c.actor.label("signed_by"),
            reviews.c.note,
            reviews.c.created_at.label("signed_at"),
        )
        .join(reviews, reviews.c.run_id == runs.c.id)
        .join(cases, cases.c.id == runs.c.case_id)
        .where(runs.c.status == JobState.DONE, runs.c.id > after_run_id)
        .order_by(runs.c.id)
    )
    if target_run_id is not None:
        query = query.where(runs.c.id <= target_run_id)
    if limit is not None:
        query = query.limit(limit)
    return db.execute(query).mappings().all()


def rows_for(batch):
    """Lookup rows for one signed batch.

    A row without a certificate belongs to a retirement that was rolled back
    before its event was enqueued.  It is skipped: an unsigned receipt must
    never show up in the archive search.
    """
    result = batch["result"] if isinstance(batch["result"], dict) else {}
    entries = result.get("rows")
    if not isinstance(entries, list):
        return []
    rows = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        asset = entry.get("炉体") or entry.get("asset")
        certificate = entry.get("退役证书") or entry.get("certificate")
        if not asset or not certificate:
            continue
        rows.append({
            "run_id": batch["id"],
            "asset": asset,
            "case_id": batch["case_id"],
            "case_title": batch["case_title"],
            "certificate": certificate,
            "archived_at": entry.get("收据时间 s", entry.get("archived_at")),
            "attempts": entry.get("领取次数", entry.get("attempts")),
            "handover_state": entry.get("交卷状态", entry.get("state")),
            "note": batch["note"],
            "signed_at": batch["signed_at"],
            "signed_by": batch["signed_by"],
        })
    return rows


def _insert_ignore(db, table, rows, keys):
    """Insert rows, ignoring rows whose primary key already exists."""
    if not rows:
        return
    if db.dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert as dialect_insert
        statement = dialect_insert(table).values(rows).on_conflict_do_nothing()
    else:
        from sqlalchemy.dialects.mysql import insert as dialect_insert
        statement = dialect_insert(table).values(rows).on_duplicate_key_update(**{
            key: table.c[key] for key in keys
        })
    db.execute(statement)


def _absorb(db, generation, batches):
    """Idempotently write lookup rows and completion markers into a generation."""
    index_rows = []
    markers = []
    for batch in batches:
        for row in rows_for(batch):
            index_rows.append({**row, "generation": generation})
        markers.append({
            "generation": generation,
            "run_id": batch["id"],
            "case_id": batch["case_id"],
            "signed_at": batch["signed_at"],
            "signed_by": batch["signed_by"],
        })
    _insert_ignore(db, receipt_index, index_rows, ("generation", "run_id", "asset"))
    _insert_ignore(db, receipt_index_runs, markers, ("generation", "run_id"))


# ---------------------------------------------------------------------------
# Pointer / generation helpers
# ---------------------------------------------------------------------------

def _lock(db):
    """Fence rebuild control (start / advance / switch / cancel)."""
    if db.dialect.name == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": LOCK_KEY})


def _lock_shared(db):
    """Fence a signature against a backfill chunk or a pointer switch.

    Signatures take the shared side and overlap each other; rebuild steps take
    the exclusive side.  A chunk is small, so a signature waits at most one
    chunk.  This ordering is what keeps a receipt from falling between two
    generations: it is either written before the switch (and reconciled into
    the new generation) or after it (into the now-live generation).
    """
    if db.dialect.name == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock_shared(:key)"), {"key": LOCK_KEY})


def _lock_generation(db, generation):
    """Serialise chunks of one generation without blocking signatures."""
    row = db.execute(
        select(receipt_index_generations.c.generation)
        .where(receipt_index_generations.c.generation == generation)
        .with_for_update()
    ).first()
    if row is None:
        raise NotFound("索引重建任务不存在")
    return get_generation(db, generation)


def active_generation(db):
    return db.execute(
        select(index_pointer.c.active_generation).where(index_pointer.c.id == POINTER)
    ).scalar_one_or_none()


def open_generations(db):
    return db.execute(
        select(receipt_index_generations.c.generation)
        .where(receipt_index_generations.c.status.in_(OPEN))
        .order_by(receipt_index_generations.c.generation)
    ).scalars().all()


def _set_pointer(db, generation):
    now = int(time())
    changed = db.execute(update(index_pointer).where(index_pointer.c.id == POINTER).values(
        active_generation=generation, updated_at=now,
    )).rowcount
    if not changed:
        db.execute(insert(index_pointer).values(
            id=POINTER, active_generation=generation, updated_at=now,
        ))


def _ensure_seed(db):
    """Create the baseline generation on a fresh database.

    The baseline absorbs every batch that was signed before this feature
    existed, so an upgraded archive room keeps all of its history.
    """
    if active_generation(db) is not None:
        return
    now = int(time())
    generation = db.execute(insert(receipt_index_generations).values(
        status=ACTIVE, cursor_run_id=0, target_run_id=0,
        created_at=now, finished_at=now, activated_at=now,
    )).inserted_primary_key[0]
    _absorb(db, generation, signed_batches(db))
    _set_pointer(db, generation)


def ensure_seed():
    from ..config.resources import engine
    with engine.begin() as db:
        _lock(db)
        _ensure_seed(db)


def get_generation(db, generation):
    row = db.execute(select(receipt_index_generations).where(
        receipt_index_generations.c.generation == generation,
    )).mappings().first()
    if row is None:
        raise NotFound("索引重建任务不存在")
    state = dict(row)
    state["indexed_runs"] = db.scalar(
        select(func.count()).select_from(receipt_index_runs).where(
            receipt_index_runs.c.generation == generation,
        )
    )
    state["indexed_receipts"] = db.scalar(
        select(func.count()).select_from(receipt_index).where(
            receipt_index.c.generation == generation,
        )
    )
    return state


def list_generations(db, limit=20):
    run_count = (
        select(func.count()).select_from(receipt_index_runs)
        .where(receipt_index_runs.c.generation == receipt_index_generations.c.generation)
        .correlate(receipt_index_generations).scalar_subquery()
    )
    receipt_count = (
        select(func.count()).select_from(receipt_index)
        .where(receipt_index.c.generation == receipt_index_generations.c.generation)
        .correlate(receipt_index_generations).scalar_subquery()
    )
    return [dict(row) for row in db.execute(
        select(receipt_index_generations, run_count.label("indexed_runs"),
               receipt_count.label("indexed_receipts"))
        .order_by(receipt_index_generations.c.generation.desc()).limit(limit)
    ).mappings()]


# ---------------------------------------------------------------------------
# Rebuild lifecycle
# ---------------------------------------------------------------------------

def start_rebuild(db, actor):
    """Start a rebuild, or resume the open one when retried after a failure."""
    _lock(db)
    _ensure_seed(db)
    existing = db.execute(
        select(receipt_index_generations.c.generation)
        .where(receipt_index_generations.c.status.in_(OPEN))
        .order_by(receipt_index_generations.c.generation)
        .limit(1)
    ).scalar_one_or_none()
    if existing is not None:
        return get_generation(db, existing)
    target = db.execute(select(func.max(runs.c.id)).where(
        runs.c.status == JobState.DONE,
    )).scalar_one_or_none() or 0
    now = int(time())
    generation = db.execute(insert(receipt_index_generations).values(
        status=BUILDING, cursor_run_id=0, target_run_id=target, created_at=now,
    )).inserted_primary_key[0]
    audit.record(db, "index_rebuild_start", actor, "generation", generation)
    return get_generation(db, generation)


def advance(db, generation, limit=CHUNK):
    """Absorb the next chunk of signed batches; safe to retry after a failure."""
    _lock(db)
    state = _lock_generation(db, generation)
    if state["status"] not in OPEN:
        return state
    batches = signed_batches(
        db, after_run_id=state["cursor_run_id"], target_run_id=state["target_run_id"], limit=limit,
    )
    if batches:
        _absorb(db, generation, batches)
        cursor = batches[-1]["id"]
    else:
        # Nothing signed past the cursor: the backfill is complete.  Batches
        # signed later are appended live by ``append_signed``.
        cursor = state["target_run_id"]
    done = cursor >= state["target_run_id"]
    db.execute(update(receipt_index_generations).where(
        receipt_index_generations.c.generation == generation,
    ).values(
        cursor_run_id=cursor,
        status=READY if done else BUILDING,
        finished_at=int(time()) if done else None,
    ))
    return get_generation(db, generation)


def reconcile(db, generation):
    """Absorb every signed batch the backfill might have missed.

    Comparing the completion markers with the signed batches makes activation
    idempotent and guarantees that an early batch signed after the backfill
    had passed its run id still lands in the new index.
    """
    state = get_generation(db, generation)
    if state["status"] not in OPEN:
        return state
    marker = (
        select(receipt_index_runs.c.run_id)
        .where(receipt_index_runs.c.generation == generation)
        .scalar_subquery()
    )
    missing = db.execute(
        select(
            runs.c.id, runs.c.case_id, runs.c.result,
            cases.c.title.label("case_title"),
            reviews.c.actor.label("signed_by"),
            reviews.c.note,
            reviews.c.created_at.label("signed_at"),
        )
        .join(reviews, reviews.c.run_id == runs.c.id)
        .join(cases, cases.c.id == runs.c.case_id)
        .where(runs.c.status == JobState.DONE, runs.c.id.not_in(marker))
        .order_by(runs.c.id)
    ).mappings().all()
    _absorb(db, generation, missing)
    if state["status"] == BUILDING:
        db.execute(update(receipt_index_generations).where(
            receipt_index_generations.c.generation == generation,
        ).values(status=READY, cursor_run_id=state["target_run_id"], finished_at=int(time())))
    return get_generation(db, generation)


def activate(db, generation, actor):
    """Reconcile and publish a generation with one atomic pointer update."""
    _lock(db)
    state = get_generation(db, generation)
    if state["status"] == ACTIVE:
        return state
    if state["status"] not in OPEN:
        raise Conflict("该索引不能切换")
    reconcile(db, generation)
    now = int(time())
    previous = active_generation(db)
    _set_pointer(db, generation)
    db.execute(update(receipt_index_generations).where(
        receipt_index_generations.c.generation == generation,
    ).values(status=ACTIVE, activated_at=now))
    if previous is not None and previous != generation:
        db.execute(update(receipt_index_generations).where(
            receipt_index_generations.c.generation == previous,
        ).values(status=RETIRED))
    audit.record(db, "index_rebuild_activate", actor, "generation", generation)
    return get_generation(db, generation)


def tick(actor="worker", chunk=CHUNK):
    """Advance one chunk and publish the finished generation.

    Called by the worker loop in its own transaction.  A crash between two
    chunks rolls the current chunk back; the next call resumes at the last
    committed cursor and the idempotent upserts prevent duplicates.  Once the
    backfill is complete the switch happens once, under the same lock that
    signatures share, so no receipt can slip between the two generations.
    """
    from ..config.resources import engine
    try:
        with engine.begin() as db:
            generation = db.execute(
                select(receipt_index_generations.c.generation)
                .where(receipt_index_generations.c.status == BUILDING)
                .order_by(receipt_index_generations.c.generation)
                .limit(1)
            ).scalar_one_or_none()
            if generation is None:
                # Resume a switch interrupted after the backfill was completed.
                generation = db.execute(
                    select(receipt_index_generations.c.generation)
                    .where(receipt_index_generations.c.status == READY)
                    .order_by(receipt_index_generations.c.generation)
                    .limit(1)
                ).scalar_one_or_none()
                if generation is None:
                    return None
                return activate(db, generation, actor)
            state = advance(db, generation, chunk)
            if state["status"] == READY:
                state = activate(db, generation, actor)
            return state
    except ReceiptError:
        # Another operator cancelled or published it between our two reads.
        return None


def cancel(db, generation, actor):
    _lock(db)
    state = get_generation(db, generation)
    if state["status"] == ACTIVE:
        raise Conflict("当前生效的索引不能取消")
    if state["status"] != CANCELLED:
        db.execute(update(receipt_index_generations).where(
            receipt_index_generations.c.generation == generation,
        ).values(status=CANCELLED))
        audit.record(db, "index_rebuild_cancel", actor, "generation", generation)
    return get_generation(db, generation)


# ---------------------------------------------------------------------------
# Search and live append
# ---------------------------------------------------------------------------

def search(db, asset, case_id=None, limit=100):
    """Every indexed receipt for one oven, newest signature first.

    The active generation is resolved inside the same statement as the rows,
    so a concurrent switch yields either the old or the new complete
    snapshot, never a mixture and never a gap.
    """
    pointer = select(index_pointer.c.active_generation).where(
        index_pointer.c.id == POINTER,
    ).scalar_subquery()
    query = (
        select(receipt_index)
        .where(receipt_index.c.generation == pointer, receipt_index.c.asset == asset)
        .order_by(receipt_index.c.signed_at.desc(), receipt_index.c.run_id.desc())
        .limit(limit)
    )
    if case_id is not None:
        query = query.where(receipt_index.c.case_id == case_id)
    return [dict(row) for row in db.execute(query).mappings()]


def append_signed(db, run_id):
    """Project a freshly signed batch into the live and in-flight indexes.

    Runs inside the signing transaction, so the new receipt is searchable the
    moment the signature commits -- also while a rebuild is still catching up.
    """
    _lock_shared(db)
    batch = db.execute(
        select(
            runs.c.id, runs.c.case_id, runs.c.result,
            cases.c.title.label("case_title"),
            reviews.c.actor.label("signed_by"),
            reviews.c.note,
            reviews.c.created_at.label("signed_at"),
        )
        .join(reviews, reviews.c.run_id == runs.c.id)
        .join(cases, cases.c.id == runs.c.case_id)
        .where(runs.c.id == run_id)
    ).mappings().first()
    if batch is None:
        return
    generations = set(open_generations(db))
    live = active_generation(db)
    if live is not None:
        generations.add(live)
    for generation in sorted(generations):
        _absorb(db, generation, [batch])


def stats(db):
    generation = active_generation(db)
    if generation is None:
        return {"generation": 0, "receipts": 0, "ovens": 0}
    row = db.execute(
        select(
            func.count().label("receipts"),
            func.count(func.distinct(receipt_index.c.asset)).label("ovens"),
        ).where(receipt_index.c.generation == generation)
    ).one()
    return {"generation": generation, "receipts": row.receipts or 0, "ovens": row.ovens or 0}
