#!/usr/bin/env python
"""
One-time migration: move product images into Supabase Storage and rewrite
`products.metadata.images` in the database to the new public storage URLs.

Run from the backend folder:

    # 1. Dry run (default) — shows what would be uploaded/updated, changes nothing
    python scripts/migrate_images_to_supabase.py

    # 2. Apply for real (local /public images)
    python scripts/migrate_images_to_supabase.py --apply

    # 3. Also download external images (e.g. Square CDN) and re-host them
    python scripts/migrate_images_to_supabase.py --apply --include-remote

The service role key can be supplied via the environment or --service-key:

    SUPABASE_SERVICE_ROLE_KEY=... python scripts/migrate_images_to_supabase.py --apply

Environment:
    DATABASE_URL                Read from backend/.env automatically.
    SUPABASE_URL                Defaults to https://<ref>.supabase.co derived
                                from a direct Supabase DATABASE_URL. Required
                                when DATABASE_URL uses a pooler host.
    SUPABASE_SERVICE_ROLE_KEY   Required for --apply (Supabase Dashboard →
                                Project Settings → API → service_role).
    SUPABASE_STORAGE_BUCKET     Defaults to "product-images".

Notes:
    * Images already in this Supabase bucket are skipped (safe to re-run).
    * External http(s) images are skipped unless --include-remote is passed.
    * Each product gets its own object key: products/<product-id>.<ext>,
      so products that share a name no longer overwrite each other.
    * Files that no longer exist in public/ (e.g. images uploaded before the
      Supabase fix) are reported as MISSING and must be re-uploaded from the
      admin portal.
    * Local files are NOT deleted — they remain in the repo as a fallback.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import mimetypes
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

# Windows consoles default to cp1252, which cannot print the arrows/check marks
# used in this script's progress output.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(BACKEND_DIR / ".env")

# Also pick up Supabase settings from the frontend .env.local when present.
FRONTEND_ENV = BACKEND_DIR.parent / "murad-sweets-user-frontend" / ".env.local"
if FRONTEND_ENV.is_file():
    load_dotenv(FRONTEND_ENV, override=False)

from sqlalchemy import select  # noqa: E402
from sqlalchemy.ext.asyncio import (  # noqa: E402
    async_sessionmaker,
    create_async_engine,
)

from app.core.config import settings  # noqa: E402
from app.models.category import Category  # noqa: E402,F401  (registers the mapper)
from app.models.product import Product  # noqa: E402

DEFAULT_PUBLIC_DIR = BACKEND_DIR.parent / "murad-sweets-user-frontend" / "public"
DEFAULT_BUCKET = "product-images"
# DB rows that still point at a filename that was never created with that exact
# spelling. Keyed by lower-cased stored filename, valued by the real file.
LEGACY_FILENAME_ALIASES = {
    "katharibhog.webp": "KatariBhog.webp",   # "Kathari Bhog" row → KatariBhog.webp
    "roshogolla.webp": "ClassRoshGolla.webp",  # "Roshogolla" row → ClassRoshGolla.webp
}
IMAGE_EXTENSIONS = {".webp", ".jpg", ".jpeg", ".png", ".gif"}
CONTENT_TYPE_EXTENSIONS = {
    ".webp": "image/webp",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
}


# ─── Supabase Storage helpers (stdlib only, no extra dependencies) ───────────


def _request(
    method: str,
    url: str,
    service_key: str,
    data: bytes | None = None,
    content_type: str | None = None,
    extra_headers: dict[str, str] | None = None,
) -> tuple[int, bytes]:
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", f"Bearer {service_key}")
    req.add_header("apikey", service_key)
    if content_type:
        req.add_header("Content-Type", content_type)
    for key, value in (extra_headers or {}).items():
        req.add_header(key, value)

    try:
        with urllib.request.urlopen(req, timeout=60) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def ensure_public_bucket(base_url: str, bucket: str, service_key: str) -> None:
    status, _ = _request(
        "GET", f"{base_url}/storage/v1/bucket/{bucket}", service_key
    )
    if status == 200:
        # Make sure an existing bucket is publicly readable.
        _request(
            "PUT",
            f"{base_url}/storage/v1/bucket/{bucket}",
            service_key,
            data=json.dumps({"public": True}).encode("utf-8"),
            content_type="application/json",
        )
        return

    status, body = _request(
        "POST",
        f"{base_url}/storage/v1/bucket",
        service_key,
        data=json.dumps(
            {"id": bucket, "name": bucket, "public": True}
        ).encode("utf-8"),
        content_type="application/json",
    )
    if status not in (200, 201):
        raise RuntimeError(
            f"Could not create bucket '{bucket}' ({status}): {body[:300]!r}"
        )


def upload_bytes(
    base_url: str,
    bucket: str,
    object_key: str,
    data: bytes,
    content_type: str,
    service_key: str,
) -> str:
    encoded_key = urllib.parse.quote(object_key, safe="/")
    status, body = _request(
        "POST",
        f"{base_url}/storage/v1/object/{bucket}/{encoded_key}",
        service_key,
        data=data,
        content_type=content_type,
        extra_headers={"x-upsert": "true", "cache-control": "31536000"},
    )
    if status not in (200, 201):
        raise RuntimeError(
            f"Upload failed for {object_key} ({status}): {body[:300]!r}"
        )
    return f"{base_url}/storage/v1/object/public/{bucket}/{encoded_key}"


def download_remote(url: str) -> tuple[bytes, str]:
    req = urllib.request.Request(
        url, headers={"User-Agent": "murad-sweets-image-migration/1.0"}
    )
    with urllib.request.urlopen(req, timeout=60) as response:
        return response.read(), response.headers.get_content_type()


# ─── Helpers ─────────────────────────────────────────────────────────────────


def derive_supabase_url(database_url: str) -> str | None:
    """Derive https://<ref>.supabase.co from a direct Supabase DB URL."""
    normalized = database_url.replace("postgresql+asyncpg://", "postgresql://", 1)
    host = urllib.parse.urlparse(normalized).hostname or ""
    if host.startswith("db.") and host.endswith(".supabase.co"):
        return f"https://{host[len('db.'):]}"
    return None


def resolve_local_file(public_dir: Path, image_path: str) -> Path | None:
    """Map a stored image path like '/GulabJamun.webp?v=123' to a real file."""
    clean = urllib.parse.unquote(image_path.split("?", 1)[0].split("#", 1)[0])
    relative = clean.lstrip("/")
    candidate = public_dir / relative

    if candidate.is_file():
        return candidate

    # The backend previously rewrote .png → .webp in metadata.
    for ext in (".webp", ".png", ".jpg", ".jpeg"):
        alternative = candidate.with_suffix(ext)
        if alternative.is_file():
            return alternative

    # Case-insensitive fallback (e.g. "Kalojam.webp" vs "KaloJam.webp").
    parent = candidate.parent
    if parent.is_dir():
        target = candidate.name.lower()
        for entry in parent.iterdir():
            if entry.is_file() and entry.name.lower() == target:
                return entry

    # Legacy spellings stored in the DB that never matched a real filename.
    alias = LEGACY_FILENAME_ALIASES.get(candidate.name.lower())
    if alias:
        alias_path = public_dir / alias
        if alias_path.is_file():
            return alias_path

    return None


def object_key_for(product_id, index: int, extension: str) -> str:
    # Keep the first image at products/<id>.webp so it matches what the admin
    # edit form writes when replacing an image.
    if index == 0:
        return f"products/{product_id}{extension}"
    return f"products/{product_id}-{index}{extension}"


def is_our_storage_url(url: str, base_url: str, bucket: str) -> bool:
    return url.startswith(f"{base_url}/storage/v1/object/public/{bucket}/")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Move product images into Supabase Storage."
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Actually upload files and update the database (default: dry run).",
    )
    parser.add_argument(
        "--include-remote",
        action="store_true",
        help="Also download external http(s) images (e.g. Square CDN) and re-host them.",
    )
    parser.add_argument(
        "--public-dir",
        default=str(DEFAULT_PUBLIC_DIR),
        help=f"Frontend public directory (default: {DEFAULT_PUBLIC_DIR})",
    )
    parser.add_argument(
        "--bucket",
        default=os.getenv("SUPABASE_STORAGE_BUCKET", DEFAULT_BUCKET),
        help="Supabase Storage bucket name (default: product-images)",
    )
    parser.add_argument(
        "--supabase-url",
        default=os.getenv("SUPABASE_URL", ""),
        help="Supabase project URL (default: derived from DATABASE_URL)",
    )
    parser.add_argument(
        "--service-key",
        default=os.getenv("SUPABASE_SERVICE_ROLE_KEY", ""),
        help="Supabase service_role key (default: SUPABASE_SERVICE_ROLE_KEY)",
    )
    parser.add_argument(
        "--database-url",
        default=os.getenv("DATABASE_URL", settings.DATABASE_URL),
        help="Database URL (default: DATABASE_URL from backend/.env)",
    )
    return parser.parse_args()


async def run(args: argparse.Namespace) -> int:
    public_dir = Path(args.public_dir).resolve()
    if not public_dir.is_dir():
        print(f"ERROR: public directory not found: {public_dir}")
        return 1

    base_url = (
        args.supabase_url or derive_supabase_url(args.database_url) or ""
    ).rstrip("/")
    service_key = args.service_key
    bucket = args.bucket

    if not base_url:
        print(
            "ERROR: could not determine SUPABASE_URL. Pass --supabase-url or set "
            "SUPABASE_URL (needed when DATABASE_URL uses a pooler host)."
        )
        return 1

    if args.apply and not service_key:
        print(
            "ERROR: --apply requires a Supabase service role key. Pass "
            "--service-key or set SUPABASE_SERVICE_ROLE_KEY."
        )
        return 1

    print(f"Mode:           {'APPLY' if args.apply else 'DRY RUN'}")
    print(f"Public dir:     {public_dir}")
    print(f"Supabase:       {base_url}")
    print(f"Bucket:         {bucket}")
    print(f"Include remote: {'yes' if args.include_remote else 'no'}")
    print()

    if args.apply:
        ensure_public_bucket(base_url, bucket, service_key)

    database_url = args.database_url
    if database_url.startswith("postgresql://"):
        database_url = database_url.replace("postgresql://", "postgresql+asyncpg://", 1)
    elif database_url.startswith("postgres://"):
        database_url = database_url.replace("postgres://", "postgresql+asyncpg://", 1)

    engine = create_async_engine(
        database_url,
        echo=False,
        future=True,
        connect_args={"statement_cache_size": 0},
    )
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    uploaded = 0
    pending_uploads = 0
    updated_products = 0
    skipped_bucket = 0
    skipped_external = 0
    missing: list[tuple[str, str]] = []

    async with session_factory() as db:
        result = await db.execute(select(Product).order_by(Product.name))
        products = list(result.scalars())

        for product in products:
            metadata = product.metadata_json or {}
            images = metadata.get("images")
            if not isinstance(images, list) or not images:
                continue

            new_images = list(images)
            tasks: list[tuple[int, str, str, str]] = []  # index, kind, source, key

            for index, image in enumerate(images):
                if not isinstance(image, str):
                    continue

                if image.startswith(("http://", "https://")):
                    if is_our_storage_url(image, base_url, bucket):
                        skipped_bucket += 1
                        continue
                    if not args.include_remote:
                        skipped_external += 1
                        continue
                    extension = Path(
                        urllib.parse.urlparse(image).path
                    ).suffix.lower()
                    if extension not in IMAGE_EXTENSIONS:
                        extension = ".webp"
                    tasks.append(
                        (
                            index,
                            "remote",
                            image,
                            object_key_for(product.id, index, extension),
                        )
                    )
                    continue

                local_file = resolve_local_file(public_dir, image)
                if local_file is None:
                    missing.append((product.name, image))
                    continue

                extension = local_file.suffix.lower() or ".webp"
                tasks.append(
                    (
                        index,
                        "local",
                        str(local_file),
                        object_key_for(product.id, index, extension),
                    )
                )

            if not tasks:
                continue

            for index, kind, source, object_key in tasks:
                encoded_key = urllib.parse.quote(object_key, safe="/")
                public_url = (
                    f"{base_url}/storage/v1/object/public/{bucket}/{encoded_key}"
                )

                if args.apply:
                    if kind == "local":
                        file_path = Path(source)
                        data = file_path.read_bytes()
                        # Windows' mimetypes module reads the registry and often
                        # returns None for .webp, so fall back to our own map.
                        content_type = (
                            mimetypes.guess_type(file_path.name)[0]
                            or CONTENT_TYPE_EXTENSIONS.get(
                                file_path.suffix.lower(), "application/octet-stream"
                            )
                        )
                        label = file_path.name
                    else:
                        data, content_type = download_remote(source)
                        if content_type in ("", "application/octet-stream"):
                            extension = Path(
                                urllib.parse.urlparse(source).path
                            ).suffix.lower()
                            content_type = CONTENT_TYPE_EXTENSIONS.get(
                                extension, content_type or "application/octet-stream"
                            )
                        label = source
                    public_url = upload_bytes(
                        base_url, bucket, object_key, data, content_type, service_key
                    )
                    uploaded += 1
                else:
                    label = Path(source).name if kind == "local" else source
                    pending_uploads += 1

                new_images[index] = public_url
                print(
                    f"  {'uploaded' if args.apply else 'would upload'}: "
                    f"{label} → {object_key}"
                )

            if args.apply:
                product.metadata_json = {**metadata, "images": new_images}
                await db.commit()
                updated_products += 1
            else:
                updated_products += 1

            print(f"✓ {product.name}")

    await engine.dispose()

    print()
    print("── Summary ─────────────────────────────────────────────")
    print(f"  Products updated:        {updated_products}")
    if args.apply:
        print(f"  Images uploaded:         {uploaded}")
    else:
        print(f"  Images to upload:        {pending_uploads}")
    print(f"  Already in bucket (kept): {skipped_bucket}")
    print(f"  External left alone:     {skipped_external}")
    print(f"  Missing local files:     {len(missing)}")

    if missing:
        print()
        print("MISSING — these images no longer exist in public/ and must be")
        print("re-uploaded from the admin portal (/history → Products):")
        for product_name, image in missing:
            print(f"  - {product_name}: {image}")

    if not args.apply:
        print()
        print("Dry run only. Re-run with --apply to upload and update the database.")

    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(run(parse_args())))
