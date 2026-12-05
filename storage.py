import re
import time
import uuid
import zipfile
from collections.abc import Iterator
from functools import lru_cache
from urllib.parse import quote

import boto3
from botocore.config import Config
from fastapi import HTTPException

from config import settings

CONTENT_TYPE_EXTENSIONS = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
}

MAX_UPLOAD_BYTES = 2 * 1024 * 1024

@lru_cache
def get_s3_client():
    # A blank/misconfigured AWS_REGION fails here with a clear error instead
    # of silently producing a malformed endpoint. addressing_style="virtual"
    # is required too: boto3's generate_presigned_post omits the region from
    # the host under the default "auto" style, which makes S3 307-redirect
    # to the correct regional endpoint — and that redirect breaks the
    # browser's cross-origin POST (fetch can't carry a multipart/form-data
    # body through a cross-origin redirect and still satisfy CORS on the
    # second hop).
    if not settings.aws_region:
        raise RuntimeError("AWS_REGION is not configured")
    return boto3.client(
        "s3",
        region_name=settings.aws_region,
        aws_access_key_id=settings.aws_access_key_id,
        aws_secret_access_key=settings.aws_secret_access_key.get_secret_value(),
        config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"}),
            )

def build_image_key(artist_slug: str, content_type: str) -> str:
    extension = CONTENT_TYPE_EXTENSIONS[content_type]
    return f"images/{artist_slug}/{uuid.uuid4().hex}{extension}"

def build_merch_image_key(artist_slug: str, content_type: str) -> str:
    extension = CONTENT_TYPE_EXTENSIONS[content_type]
    return f"merch/{artist_slug}/{uuid.uuid4().hex}{extension}"

def build_public_url(key: str) -> str:
    return f"https://{settings.cdn_domain}/{key}"

def generate_presigned_upload(
    key: str, content_type: str, expires_in: int = 300, bucket: str | None = None, max_bytes: int = MAX_UPLOAD_BYTES
) -> dict:
    return get_s3_client().generate_presigned_post(
        Bucket=bucket or settings.s3_bucket_name,
        Key=key,
        Fields={"Content-Type": content_type},
        Conditions=[
            {"Content-Type": content_type},
            ["content-length-range", 1, max_bytes],
        ],
        ExpiresIn=expires_in,
    )

def delete_object(key: str, bucket: str | None = None) -> None:
    get_s3_client().delete_object(Bucket=bucket or settings.s3_bucket_name, Key=key)

# --- Private bucket: press recordings ---

MB = 1024 * 1024

# kind -> (accepted content types and their extension, size cap)
PRESS_UPLOADS = {
    "cover": ({"image/jpeg": "jpg", "image/png": "png"}, 15 * MB),
    "audio": ({"audio/mpeg": "mp3"}, 30 * MB),
    "master": ({"audio/wav": "wav", "audio/x-wav": "wav", "audio/flac": "flac", "audio/x-flac": "flac"}, 200 * MB),
}

PRESS_URL_SECONDS = 3600

def private_bucket() -> str:
    if not settings.s3_private_bucket_name:
        raise HTTPException(status_code=503, detail="Press storage is not configured")
    return settings.s3_private_bucket_name

def build_press_key(user_id: int, kind: str, content_type: str) -> str:
    return f"press/{user_id}/{uuid.uuid4().hex}.{PRESS_UPLOADS[kind][0][content_type]}"

def is_press_key(key: str, user_id: int, kind: str) -> bool:
    """Only a key this server issued to this artist, for this kind of file."""
    extensions = "|".join(set(PRESS_UPLOADS[kind][0].values()))
    return re.fullmatch(rf"press/{user_id}/[0-9a-f]{{32}}\.({extensions})", key) is not None

def safe_filename(name: str) -> str:
    cleaned = re.sub(r'[\x00-\x1f/\\:*?"<>|]+', " ", name)
    return " ".join(cleaned.split()).strip(" .") or "file"

def presigned_get(key: str, filename: str | None = None) -> str:
    params = {"Bucket": private_bucket(), "Key": key}
    if filename:
        ascii_name = filename.encode("ascii", "replace").decode()
        params["ResponseContentDisposition"] = (
            f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(filename)}"
        )
    return get_s3_client().generate_presigned_url("get_object", Params=params, ExpiresIn=PRESS_URL_SECONDS)

class _ZipSink:
    """Write-only, unseekable target: zipfile then streams with data descriptors."""

    def __init__(self):
        self.chunks: list[bytes] = []

    def write(self, data: bytes) -> int:
        self.chunks.append(bytes(data))
        return len(data)

    def flush(self) -> None:
        pass

    def pop(self) -> bytes:
        data = b"".join(self.chunks)
        self.chunks.clear()
        return data

def stream_zip(files: list[tuple[str, str]]) -> Iterator[bytes]:
    """Zip private objects, given as (name in archive, key), without touching disk."""
    sink = _ZipSink()
    client, bucket = get_s3_client(), private_bucket()
    # Stored, not deflated: audio and JPEG barely compress.
    with zipfile.ZipFile(sink, "w") as archive:
        for name, key in files:
            body = client.get_object(Bucket=bucket, Key=key)["Body"]
            with archive.open(zipfile.ZipInfo(name, time.localtime()[:6]), "w", force_zip64=True) as entry:
                for chunk in body.iter_chunks(MB):
                    entry.write(chunk)
                    yield sink.pop()
    yield sink.pop()
