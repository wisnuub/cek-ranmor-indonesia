"""Database CRUD operations."""
import asyncio
import time
from typing import Optional
from sqlalchemy import select, or_, func
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from models import Vehicle, CrawlerJob
from adapters.base import VehicleInfo
from jenis_normalize import infer_jenis


async def save_vehicle(db: AsyncSession, info: VehicleInfo) -> Optional[Vehicle]:
    """Upsert a VehicleInfo result into the vehicles table."""
    if not info.merk and not info.model:
        return None  # Don't save empty results

    # Check if exists
    result = await db.execute(select(Vehicle).where(Vehicle.plate == info.plate))
    existing = result.scalar_one_or_none()

    data = {
        "plate":             info.plate,
        "region":            info.region,
        "region_name":       info.region_name,
        "merk":              info.merk,
        "model":             info.model,
        "tipe":              info.tipe,
        "tahun":             info.tahun,
        "warna":             info.warna,
        "jenis":             info.jenis,
        "jenis_kategori":    infer_jenis(info.jenis, info.merk, info.model, info.tipe),
        "bahan_bakar":       info.bahan_bakar,
        "cc":                info.cc,
        "pkb_pokok":         info.pkb_pokok,
        "pkb_denda":         info.pkb_denda,
        "swdkllj_pokok":     info.swdkllj_pokok,
        "swdkllj_denda":     info.swdkllj_denda,
        "total_tagihan":     info.total_tagihan,
        "jatuh_tempo_pajak": info.jatuh_tempo_pajak,
        "jatuh_tempo_stnk":  info.jatuh_tempo_stnk,
        "status_pajak":      info.status_pajak,
        "nama_pemilik":      info.nama_pemilik,
        "alamat":            info.alamat,
        # Meta fields
        "kabkota":           getattr(info, "kabkota", None),
        "sumber":            getattr(info, "sumber", None),
        "no_rangka":         getattr(info, "no_rangka", None),
    }

    if existing:
        for k, v in data.items():
            if v is not None:
                setattr(existing, k, v)
        await db.commit()
        return existing
    else:
        v = Vehicle(**data)
        db.add(v)
        await db.commit()
        await db.refresh(v)
        return v


async def search_vehicles(
    db: AsyncSession,
    q: Optional[str] = None,
    region: Optional[str] = None,
    merk: Optional[str] = None,
    jenis: Optional[str] = None,
    tahun_min: Optional[int] = None,
    tahun_max: Optional[int] = None,
    warna: Optional[str] = None,
    kabkota: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
) -> dict:
    stmt = select(Vehicle)
    count_stmt = select(func.count()).select_from(Vehicle)

    filters = []

    # Full-text search across merk + model + tipe
    if q:
        terms = q.strip().split()
        for term in terms:
            pat = f"%{term}%"
            filters.append(
                or_(
                    Vehicle.merk.ilike(pat),
                    Vehicle.model.ilike(pat),
                    Vehicle.tipe.ilike(pat),
                )
            )

    if region:
        filters.append(Vehicle.region == region)
    if merk:
        filters.append(Vehicle.merk.ilike(f"%{merk}%"))
    if jenis:
        filters.append(Vehicle.jenis_kategori == jenis)
    if warna:
        filters.append(Vehicle.warna.ilike(f"%{warna}%"))
    if kabkota:
        filters.append(Vehicle.kabkota.ilike(f"%{kabkota}%"))
    if tahun_min:
        filters.append(Vehicle.tahun >= tahun_min)
    if tahun_max:
        filters.append(Vehicle.tahun <= tahun_max)

    if filters:
        from sqlalchemy import and_
        stmt = stmt.where(and_(*filters))
        count_stmt = count_stmt.where(and_(*filters))

    total_result = await db.execute(count_stmt)
    total = total_result.scalar() or 0

    stmt = stmt.order_by(Vehicle.updated_at.desc()).limit(limit).offset(offset)
    rows = await db.execute(stmt)
    vehicles = rows.scalars().all()

    return {
        "total": total,
        "limit": limit,
        "offset": offset,
        "results": [v.to_dict() for v in vehicles],
    }


# Full-table aggregates take 20+ s once the vehicles table has millions of rows,
# and the status page polls every 10 s. Serve a cached copy and refresh it in
# the background (stale-while-revalidate) so requests never pile up.
STATS_TTL = 300
_stats_value: Optional[dict] = None
_stats_at: float = 0.0
_stats_task: Optional[asyncio.Task] = None


async def _refresh_db_stats() -> dict:
    global _stats_value, _stats_at
    from database import AsyncSessionLocal
    t0 = time.time()
    async with AsyncSessionLocal() as s:
        value = await _compute_db_stats(s)
    _stats_value, _stats_at = value, time.time()
    print(f"[stats] refreshed in {_stats_at - t0:.1f}s ({value['total_vehicles']} vehicles)")
    return value


def _ensure_stats_refresh() -> asyncio.Task:
    global _stats_task
    if _stats_task is None or _stats_task.done():
        _stats_task = asyncio.create_task(_refresh_db_stats())
        _stats_task.add_done_callback(
            lambda t: t.cancelled() or t.exception() is None
            or print(f"[stats] refresh failed: {t.exception()!r}"))
    return _stats_task


async def get_db_stats(db: Optional[AsyncSession] = None) -> dict:
    """Cached DB stats. Only the very first call (before warm-up) waits."""
    if time.time() - _stats_at >= STATS_TTL:
        task = _ensure_stats_refresh()
        if _stats_value is None:
            return await asyncio.shield(task)
    return _stats_value


async def _compute_db_stats(db: AsyncSession) -> dict:
    by_region = await db.execute(
        select(Vehicle.region, Vehicle.region_name, func.count().label("count"))
        .group_by(Vehicle.region, Vehicle.region_name)
        .order_by(func.count().desc())
    )
    by_merk = await db.execute(
        select(Vehicle.merk, func.count().label("count"))
        .where(Vehicle.merk.isnot(None))
        .group_by(Vehicle.merk)
        .order_by(func.count().desc())
        .limit(20)
    )
    regions = [{"region": r, "name": n, "count": c} for r, n, c in by_region]
    return {
        # Sum of the per-region counts: avoids a third full-table scan.
        "total_vehicles": sum(r["count"] for r in regions),
        "by_region": regions,
        "top_merks": [{"merk": m, "count": c} for m, c in by_merk],
    }


# ── Crawler Job ─────────────────────────────────────────────────────

async def list_crawler_jobs(db: AsyncSession) -> list[CrawlerJob]:
    result = await db.execute(select(CrawlerJob))
    return list(result.scalars().all())


async def get_or_create_crawler_job(db: AsyncSession, region: str) -> CrawlerJob:
    result = await db.execute(select(CrawlerJob).where(CrawlerJob.region == region))
    job = result.scalar_one_or_none()
    if not job:
        job = CrawlerJob(region=region)
        db.add(job)
        await db.commit()
        await db.refresh(job)
    return job


async def update_crawler_job(db: AsyncSession, region: str, **kwargs):
    result = await db.execute(select(CrawlerJob).where(CrawlerJob.region == region))
    job = result.scalar_one_or_none()
    if job:
        for k, v in kwargs.items():
            setattr(job, k, v)
        await db.commit()
