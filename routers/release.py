from fastapi import APIRouter, Depends, HTTPException, status
from typing import Annotated
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from database import get_db
from auth import CurrentUser
import models
from schemas import (
    PressReleaseResponse,
    PressReleaseUpdate,
    PressTrackCreate,
    PressTrackResponse,
    PressTrackUpdate,
    PressUploadRequest,
    PressUploadResponse,
)
from storage import (
    PRESS_UPLOADS,
    build_press_key,
    delete_object,
    generate_presigned_upload,
    is_press_key,
    presigned_get,
    private_bucket,
    safe_filename,
)

router = APIRouter()

DbSession = Annotated[AsyncSession, Depends(get_db)]

# Uploads abandoned before saving stay in the bucket. ponytail: add a lifecycle
# rule or a sweep if storage cost ever shows it.


def _extension(key: str) -> str:
    return key.rsplit(".", 1)[-1]


async def _release_row(db: DbSession, user_id: int) -> models.PressRelease | None:
    result = await db.execute(select(models.PressRelease).where(models.PressRelease.user_id == user_id))
    return result.scalars().first()


async def _tracks(db: DbSession, user_id: int) -> list[models.PressTrack]:
    result = await db.execute(
        select(models.PressTrack)
        .where(models.PressTrack.user_id == user_id)
        .order_by(models.PressTrack.position, models.PressTrack.id)
    )
    return list(result.scalars().all())


async def _get_track(track_id: int, db: DbSession, user_id: int) -> models.PressTrack:
    result = await db.execute(
        select(models.PressTrack).where(models.PressTrack.id == track_id, models.PressTrack.user_id == user_id)
    )
    track = result.scalars().first()
    if not track:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Track not found")
    return track


async def _check_new_key(key: str, kind: str, db: DbSession, user_id: int) -> None:
    """A track file must be this artist's own, and attached only once (deletes are per key)."""
    if not is_press_key(key, user_id, kind):
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=f"Invalid {kind} file")
    result = await db.execute(
        select(models.PressTrack.id).where(
            or_(models.PressTrack.audio_key == key, models.PressTrack.master_key == key)
        )
    )
    if result.first():
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="File is already in use")


def track_filename(number: int, title: str, key: str) -> str:
    return safe_filename(f"{number:02d} {title}.{_extension(key)}")


def _track_response(track: models.PressTrack, number: int) -> PressTrackResponse:
    return PressTrackResponse(
        id=track.id,
        title=track.title,
        position=track.position,
        duration_seconds=track.duration_seconds,
        stream_url=presigned_get(track.audio_key),
        download_url=presigned_get(track.audio_key, track_filename(number, track.title, track.audio_key)),
        master_url=presigned_get(track.master_key, track_filename(number, track.title, track.master_key))
        if track.master_key
        else None,
        master_format=_extension(track.master_key).upper() if track.master_key else None,
    )


async def get_release(db: DbSession, user_id: int) -> PressReleaseResponse:
    row = await _release_row(db, user_id)
    tracks = await _tracks(db, user_id)
    info = {name: getattr(row, name) for name in PressReleaseUpdate.model_fields if name != "cover_key"} if row else {}
    cover = row.cover_key if row else None
    return PressReleaseResponse(
        **info,
        cover_url=presigned_get(cover) if cover else None,
        cover_download_url=presigned_get(cover, f"cover.{_extension(cover)}") if cover else None,
        tracks=[_track_response(track, number) for number, track in enumerate(tracks, 1)],
    )


async def zip_files(db: DbSession, user_id: int) -> tuple[str, list[tuple[str, str]]]:
    """Archive name and (entry name, key) pairs: cover plus the best file of each track."""
    row = await _release_row(db, user_id)
    files = []
    if row and row.cover_key:
        files.append((f"cover.{_extension(row.cover_key)}", row.cover_key))
    for number, track in enumerate(await _tracks(db, user_id), 1):
        key = track.master_key or track.audio_key
        files.append((track_filename(number, track.title, key), key))
    return safe_filename(f"{row.title if row and row.title else 'release'}.zip"), files


async def save_release(data: PressReleaseUpdate, db: DbSession, user_id: int) -> PressReleaseResponse:
    changes = data.model_dump(exclude_unset=True)
    row = await _release_row(db, user_id)
    if not row:
        row = models.PressRelease(user_id=user_id)
        db.add(row)
    old_cover = row.cover_key
    new_cover = changes.get("cover_key")
    if new_cover and new_cover != old_cover and not is_press_key(new_cover, user_id, "cover"):
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Invalid cover file")
    for field, value in changes.items():
        setattr(row, field, value)
    await db.commit()
    if "cover_key" in changes and old_cover and old_cover != new_cover:
        delete_object(old_cover, private_bucket())
    return await get_release(db, user_id)


def create_upload_url(data: PressUploadRequest, user_id: int) -> PressUploadResponse:
    types, max_bytes = PRESS_UPLOADS[data.kind]
    if data.content_type not in types:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"A {data.kind} file must be one of {sorted(types)}",
        )
    bucket = private_bucket()
    key = build_press_key(user_id, data.kind, data.content_type)
    presigned = generate_presigned_upload(key, data.content_type, expires_in=3600, bucket=bucket, max_bytes=max_bytes)
    return PressUploadResponse(upload_url=presigned["url"], fields=presigned["fields"], key=key)


async def create_track(data: PressTrackCreate, db: DbSession, user_id: int) -> PressReleaseResponse:
    await _check_new_key(data.audio_key, "audio", db, user_id)
    if data.master_key:
        await _check_new_key(data.master_key, "master", db, user_id)
    result = await db.execute(
        select(func.max(models.PressTrack.position)).where(models.PressTrack.user_id == user_id)
    )
    last = result.scalar()
    db.add(models.PressTrack(**data.model_dump(), user_id=user_id, position=0 if last is None else last + 1))
    await db.commit()
    return await get_release(db, user_id)


async def update_track(track_id: int, data: PressTrackUpdate, db: DbSession, user_id: int) -> PressReleaseResponse:
    track = await _get_track(track_id, db, user_id)
    changes = data.model_dump(exclude_unset=True)
    # title, position and audio_key are required columns; null means "unchanged".
    for field in ("title", "position", "audio_key"):
        if changes.get(field) is None:
            changes.pop(field, None)

    replaced = []
    for field, kind in (("audio_key", "audio"), ("master_key", "master")):
        old = getattr(track, field)
        if field in changes and changes[field] != old:
            if changes[field]:
                await _check_new_key(changes[field], kind, db, user_id)
            if old:
                replaced.append(old)

    for field, value in changes.items():
        setattr(track, field, value)
    await db.commit()
    for key in replaced:
        delete_object(key, private_bucket())
    return await get_release(db, user_id)


async def delete_track(track_id: int, db: DbSession, user_id: int) -> None:
    track = await _get_track(track_id, db, user_id)
    keys = [key for key in (track.audio_key, track.master_key) if key]
    await db.delete(track)
    await db.commit()
    for key in keys:
        delete_object(key, private_bucket())


@router.get("", response_model=PressReleaseResponse)
async def get_my_release(db: DbSession, current_user: CurrentUser):
    return await get_release(db, current_user.id)


@router.put("", response_model=PressReleaseResponse)
async def save_my_release(data: PressReleaseUpdate, db: DbSession, current_user: CurrentUser):
    return await save_release(data, db, current_user.id)


@router.post("/upload-url", response_model=PressUploadResponse)
async def create_my_upload_url(data: PressUploadRequest, current_user: CurrentUser):
    return create_upload_url(data, current_user.id)


@router.post("/tracks", response_model=PressReleaseResponse, status_code=status.HTTP_201_CREATED)
async def create_my_track(data: PressTrackCreate, db: DbSession, current_user: CurrentUser):
    return await create_track(data, db, current_user.id)


@router.patch("/tracks/{track_id}", response_model=PressReleaseResponse)
async def update_my_track(track_id: int, data: PressTrackUpdate, db: DbSession, current_user: CurrentUser):
    return await update_track(track_id, data, db, current_user.id)


@router.delete("/tracks/{track_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_my_track(track_id: int, db: DbSession, current_user: CurrentUser):
    await delete_track(track_id, db, current_user.id)
