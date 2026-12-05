"""Payment-method QR images: re-encoded to PNG (metadata dropped, at most 2000 px a side), stored by ids only."""

import io
import uuid
from pathlib import Path

from PIL import Image, ImageOps

from app.config import settings
from app.services.accounting.compress import image_decode_slot
from app.services.accounting.storage import is_stored_path_safe

MAX_UPLOAD_BYTES = 5 * 1024 * 1024
MAX_SIDE = 2000
MAX_PIXELS = 12_000_000   # refuse big images before decoding (the parent's big-decode limit)


def reencode(data: bytes) -> bytes:
    """The upload as a fresh PNG no larger than MAX_SIDE a side. ValueError for anything that isn't an image."""
    if len(data) > MAX_UPLOAD_BYTES:
        raise ValueError("The QR image must be under 5 MB.")
    try:
        with Image.open(io.BytesIO(data)) as img:
            if img.format not in ("PNG", "JPEG", "WEBP", "GIF"):
                raise ValueError("Upload the QR code as a PNG or JPG image.")
            if img.width * img.height > MAX_PIXELS:
                raise ValueError("The QR image is too large.")
            with image_decode_slot(img.width * img.height):
                img = ImageOps.exif_transpose(img)
                img = img.convert("RGBA" if img.mode in ("RGBA", "LA", "P") else "RGB")
                if max(img.size) > MAX_SIDE:
                    img.thumbnail((MAX_SIDE, MAX_SIDE), Image.Resampling.LANCZOS)
                out = io.BytesIO()
                img.save(out, "PNG", optimize=True)
                return out.getvalue()
    except ValueError:
        raise
    except Exception as exc:  # truncated / corrupt files, Pillow's DecompressionBombError
        raise ValueError("That file couldn't be read as an image.") from exc


def relative_path(firm_id: uuid.UUID, method_id: uuid.UUID) -> str:
    return f"billing/{uuid.UUID(str(firm_id))}/methods/{uuid.UUID(str(method_id))}.png"


def full_path(stored: str | None) -> Path | None:
    """The file for a stored ``qr_path`` when it resolves inside the accounting root's billing folder, else None."""
    if not stored:
        return None
    root = Path(settings.accounting_root)
    full = root / stored
    if not is_stored_path_safe(str(full)) or not full.resolve().is_relative_to((root / "billing").resolve()):
        return None
    return full


def write(firm_id: uuid.UUID, method_id: uuid.UUID, png: bytes) -> str:
    rel = relative_path(firm_id, method_id)
    full = Path(settings.accounting_root) / rel
    full.parent.mkdir(parents=True, exist_ok=True)
    tmp = full.with_suffix(".tmp")
    tmp.write_bytes(png)
    tmp.replace(full)
    return rel


def remove(stored: str | None) -> None:
    full = full_path(stored)
    if full is not None:
        full.unlink(missing_ok=True)
