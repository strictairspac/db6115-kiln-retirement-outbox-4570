from sqlalchemy import BigInteger, Column, ForeignKey, Index, Integer, String, Table

from .base import metadata


# Each rebuild writes a new generation. Queries read only the generation the
# pointer currently names. Retired generations are kept intact, so a request
# that resolved the pointer just before a switch still reads a complete
# snapshot instead of a half-built index.
receipt_index_generations = Table(
    "receipt_index_generations", metadata,
    Column("generation", Integer, primary_key=True, autoincrement=True),
    Column("status", String(16), nullable=False, index=True),
    Column("cursor_run_id", Integer, nullable=False, default=0),
    Column("target_run_id", Integer, nullable=False, default=0),
    Column("created_at", BigInteger, nullable=False),
    Column("finished_at", BigInteger, nullable=True),
    Column("activated_at", BigInteger, nullable=True),
)

# One marker per signed execution batch that a generation has already
# absorbed. It keeps both the resumable backfill and the final reconciliation
# idempotent, including for batches that issued no certificate.
receipt_index_runs = Table(
    "receipt_index_runs", metadata,
    Column("generation", ForeignKey("receipt_index_generations.generation"), primary_key=True),
    Column("run_id", ForeignKey("runs.id"), primary_key=True),
    Column("case_id", Integer, nullable=False),
    Column("signed_at", BigInteger, nullable=False),
    Column("signed_by", String(48), nullable=False),
)

receipt_index = Table(
    "receipt_index", metadata,
    Column("generation", ForeignKey("receipt_index_generations.generation"), primary_key=True),
    Column("run_id", ForeignKey("runs.id"), primary_key=True),
    Column("asset", String(24), primary_key=True),
    Column("case_id", Integer, nullable=False),
    Column("case_title", String(120), nullable=False),
    Column("certificate", String(24), nullable=False),
    Column("archived_at", Integer, nullable=True),
    Column("attempts", Integer, nullable=True),
    Column("handover_state", String(24), nullable=True),
    Column("note", String(500), nullable=False),
    Column("signed_at", BigInteger, nullable=False),
    Column("signed_by", String(48), nullable=False),
    Index("ix_receipt_index_lookup", "generation", "asset", "signed_at"),
)

index_pointer = Table(
    "receipt_index_pointer", metadata,
    Column("id", Integer, primary_key=True),
    Column("active_generation", ForeignKey("receipt_index_generations.generation"), nullable=False),
    Column("updated_at", BigInteger, nullable=False),
)
