from fastapi import APIRouter, Depends, HTTPException, Query

from src.config.resources import engine
from src.controllers.access import identity, operator
from src.schemas.receipts import AssetQuery, GenerationEntry, ReceiptSearch
from src.services import receipts

router = APIRouter(prefix="/receipts", tags=["Receipts"])


def _translate(exc):
    raise HTTPException(exc.status, str(exc)) from exc


@router.get("", response_model=ReceiptSearch, dependencies=[Depends(identity)])
def search_by_asset(
    asset: str = Query(min_length=1, max_length=24),
    case_id: int | None = Query(default=None, ge=1),
):
    """Find every signed receipt of one oven across all batches."""
    try:
        code = AssetQuery(asset=asset).asset
    except ValueError as exc:
        raise HTTPException(422, "炉号只允许大写字母、数字及连字符") from exc
    with engine.connect() as db:
        found = receipts.search(db, code, case_id)
        generation = found[0]["generation"] if found else receipts.active_generation(db)
    return {"asset": code, "generation": generation or 0, "receipts": found}


@router.get("/summary", dependencies=[Depends(identity)])
def summary():
    with engine.connect() as db:
        return receipts.stats(db)


@router.get("/generations", response_model=list[GenerationEntry], dependencies=[Depends(identity)])
def generations():
    with engine.connect() as db:
        return receipts.list_generations(db)


@router.post("/rebuild", response_model=GenerationEntry, status_code=202)
def rebuild(user=Depends(operator)):
    with engine.begin() as db:
        return receipts.start_rebuild(db, user["username"])


@router.post("/rebuild/{generation}/advance", response_model=GenerationEntry)
def advance(generation: int, user=Depends(operator)):
    with engine.begin() as db:
        try:
            return receipts.advance(db, generation)
        except receipts.ReceiptError as exc:
            _translate(exc)


@router.post("/rebuild/{generation}/activate", response_model=GenerationEntry)
def activate(generation: int, user=Depends(operator)):
    with engine.begin() as db:
        try:
            return receipts.activate(db, generation, user["username"])
        except receipts.ReceiptError as exc:
            _translate(exc)


@router.post("/rebuild/{generation}/cancel", response_model=GenerationEntry)
def cancel(generation: int, user=Depends(operator)):
    with engine.begin() as db:
        try:
            return receipts.cancel(db, generation, user["username"])
        except receipts.ReceiptError as exc:
            _translate(exc)
