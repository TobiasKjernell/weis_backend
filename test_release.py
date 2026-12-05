"""End-to-end check of the press release routes. S3 is faked; the database is real.

Run against a THROWAWAY database that has had `alembic upgrade head`:
    TEST_DATABASE_URL=postgresql+psycopg://... python test_release.py
"""
import io
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile

if "TEST_DATABASE_URL" not in os.environ:
    sys.exit("set TEST_DATABASE_URL to a throwaway database")
# Environment beats .env, so nothing here can reach the real database or bucket.
os.environ.update(
    DATABASE_URL=os.environ["TEST_DATABASE_URL"],
    SECRET_KEY="test-secret-key-that-is-long-enough-for-hs256",
    AWS_ACCESS_KEY_ID="x",
    AWS_SECRET_ACCESS_KEY="x",
    AWS_REGION="eu-north-1",
    S3_BUCKET_NAME="public",
    S3_PRIVATE_BUCKET_NAME="private",
    CDN_DOMAIN="cdn.invalid",
)

import uvicorn

import storage
from main import app
from routers import release


class Body:
    def __init__(self, data):
        self.data = data

    def iter_chunks(self, size):
        for i in range(0, len(self.data), size):
            yield self.data[i : i + size]


class FakeS3:
    deleted: list[str] = []

    def generate_presigned_post(self, Bucket, Key, **_):
        return {"url": f"https://{Bucket}.invalid", "fields": {"key": Key}}

    def generate_presigned_url(self, _op, Params, **_):
        return f"https://{Params['Bucket']}.invalid/{Params['Key']}"

    def get_object(self, Bucket, Key):
        return {"Body": Body(Key.encode() * 100_000)}  # a few MB: several chunks

    def delete_object(self, Bucket, Key):
        self.deleted.append(Key)


storage.get_s3_client = lambda: FakeS3()

PORT = 8765
server = uvicorn.Server(uvicorn.Config(app, port=PORT, log_level="warning"))
threading.Thread(target=server.run, daemon=True).start()
while not server.started:
    time.sleep(0.05)


def call(method, path, token=None, body=None, form=None, expect=200):
    headers, data = {}, None
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if body is not None:
        headers["Content-Type"], data = "application/json", json.dumps(body).encode()
    if form is not None:
        data = urllib.parse.urlencode(form).encode()
    request = urllib.request.Request(f"http://127.0.0.1:{PORT}/api{path}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request) as response:
            status, raw, kind = response.status, response.read(), response.headers["content-type"]
    except urllib.error.HTTPError as error:
        status, raw, kind = error.code, error.read(), error.headers["content-type"]
    assert status == expect, f"{method} {path}: {status} {raw[:300]!r}"
    return json.loads(raw) if raw and kind and "json" in kind else raw


def make_artist(admin_token, name):
    call("POST", "/users", admin_token, {"username": name, "password": "password123", "slug": name, "display_name": name}, expect=201)
    return call("POST", "/users/token", form={"username": name, "password": "password123"})["access_token"]


def upload_key(token, kind, content_type):
    return call("POST", "/release/upload-url", token, {"kind": kind, "content_type": content_type})["key"]


# --- setup: an admin straight in the database, then two artists through the API
import asyncio

import models
from auth import create_access_token, hash_password
from database import AsyncSessionLocal, engine

engine.echo = False
run = uuid.uuid4().hex[:8]


async def make_admin():
    async with AsyncSessionLocal() as db:
        db.add(models.User(username=f"admin{run}", password_hash=hash_password("password123"), slug=f"admin{run}", display_name="A", is_admin=True))
        await db.commit()
    await engine.dispose()


asyncio.run(make_admin())
admin = create_access_token({"sub": f"admin{run}"})
slug, other_slug = f"art{run}", f"oth{run}"
artist, other = make_artist(admin, slug), make_artist(admin, other_slug)

# --- editing
assert call("GET", "/release", artist)["tracks"] == []
cover = upload_key(artist, "cover", "image/png")
saved = call("PUT", "/release", artist, {"title": "Night: Drive?", "label": "TBA", "cover_key": cover})
assert saved["title"] == "Night: Drive?" and saved["cover_url"]
assert call("PUT", "/release", artist, {"format": "EP"})["cover_url"], "omitted cover_key keeps the cover"
call("POST", "/release/upload-url", artist, {"kind": "audio", "content_type": "audio/wav"}, expect=422)

mp3, wav, mp3b = upload_key(artist, "audio", "audio/mpeg"), upload_key(artist, "master", "audio/wav"), upload_key(artist, "audio", "audio/mpeg")
call("POST", "/release/tracks", artist, {"title": "One", "audio_key": mp3, "master_key": wav, "duration_seconds": 200}, expect=201)
both = call("POST", "/release/tracks", artist, {"title": "Två / Ö", "audio_key": mp3b}, expect=201)["tracks"]
assert [t["title"] for t in both] == ["One", "Två / Ö"] and both[0]["master_format"] == "WAV" and both[1]["master_url"] is None

# someone else's file, a made-up key, and a file already attached are all refused
call("POST", "/release/tracks", other, {"title": "stolen", "audio_key": mp3}, expect=422)
call("PUT", "/release", other, {"cover_key": cover}, expect=422)
call("POST", "/release/tracks", artist, {"title": "x", "audio_key": "images/x/y.mp3"}, expect=422)
call("POST", "/release/tracks", artist, {"title": "x", "audio_key": mp3}, expect=409)
call("PATCH", f"/release/tracks/{both[0]['id']}", other, {"title": "hijack"}, expect=404)
call("DELETE", f"/release/tracks/{both[0]['id']}", other, expect=404)

# reorder, replace the audio, drop the master: old files are removed
call("PATCH", f"/release/tracks/{both[0]['id']}", artist, {"position": 5})
assert [t["title"] for t in call("GET", "/release", artist)["tracks"]] == ["Två / Ö", "One"]
call("PATCH", f"/release/tracks/{both[0]['id']}", artist, {"position": 0})
new_mp3 = upload_key(artist, "audio", "audio/mpeg")
call("PATCH", f"/release/tracks/{both[1]['id']}", artist, {"audio_key": new_mp3})
assert FakeS3.deleted[-1] == mp3b

# admin on behalf of the artist
assert call("GET", f"/users/{slug}/release", admin)["title"] == "Night: Drive?"
call("GET", f"/users/{slug}/release", artist, expect=403)

# --- press side
access = call("POST", "/press", artist, {"name": "Label", "password": "secret-one"}, expect=201)
call("POST", f"/artists/{slug}/press/verify", body={"password": "nope"}, expect=401)
press = call("POST", f"/artists/{slug}/press/verify", body={"password": "secret-one"})["token"]
call("GET", f"/artists/{slug}/press/release", expect=401)
call("GET", f"/artists/{slug}/press/release", artist, expect=401)  # an artist login is not a press token
call("GET", f"/artists/{other_slug}/press/release", press, expect=401)  # nor valid for another artist
for path in ("/release", "/press", "/images"):
    call("GET", path, press, expect=401)  # and a press token is never a login
listing = call("GET", f"/artists/{slug}/press/release", press)
assert len(listing["tracks"]) == 2

raw = call("POST", f"/artists/{slug}/press/release/zip", form={"token": press})
with zipfile.ZipFile(io.BytesIO(raw)) as archive:
    assert archive.testzip() is None
    assert archive.namelist() == ["cover.png", "01 One.wav", "02 Två Ö.mp3"], archive.namelist()
    assert archive.read("01 One.wav") == wav.encode() * 100_000

call("PATCH", f"/press/{access['id']}", artist, {"is_blocked": True})
call("GET", f"/artists/{slug}/press/release", press, expect=401)
call("POST", f"/artists/{slug}/press/release/zip", form={"token": press}, expect=401)

# --- deleting
call("DELETE", f"/release/tracks/{both[0]['id']}", artist, expect=204)
assert {mp3, wav} <= set(FakeS3.deleted)
assert call("PUT", "/release", artist, {"cover_key": None})["cover_url"] is None and FakeS3.deleted[-1] == cover

server.should_exit = True
print("OK")
