from pydantic import BaseModel, Field, field_validator

from src.domain.inputs import ASSET_CODE


class ReceiptEntry(BaseModel):
    generation: int
    run_id: int
    asset: str
    case_id: int
    case_title: str
    certificate: str
    archived_at: int | None
    attempts: int | None
    handover_state: str | None
    note: str
    signed_at: int
    signed_by: str


class ReceiptSearch(BaseModel):
    asset: str
    receipts: list[ReceiptEntry]
    generation: int


class GenerationEntry(BaseModel):
    generation: int
    status: str
    cursor_run_id: int
    target_run_id: int
    created_at: int
    finished_at: int | None
    activated_at: int | None
    indexed_runs: int = 0
    indexed_receipts: int = 0


class AssetQuery(BaseModel):
    asset: str = Field(min_length=1, max_length=24)

    @field_validator("asset")
    @classmethod
    def check_asset(cls, asset):
        asset = asset.strip().upper()
        if not ASSET_CODE.fullmatch(asset):
            raise ValueError("炉号只允许大写字母、数字及连字符")
        return asset
