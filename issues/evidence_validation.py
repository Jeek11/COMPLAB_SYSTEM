"""Validation for optional laboratory issue evidence uploads."""
from pathlib import Path
from django.core.exceptions import ValidationError
from PIL import Image, UnidentifiedImageError

MAX_EVIDENCE_BYTES = 5 * 1024 * 1024
ALLOWED_IMAGE_FORMATS = {".jpg": "JPEG", ".jpeg": "JPEG", ".png": "PNG", ".webp": "WEBP"}

def validate_issue_evidence(value):
    """Allow only valid JPG/PNG/WEBP images or PDF documents, up to 5 MB."""
    if not value:
        return
    ext = Path(value.name).suffix.lower()
    if ext not in (*ALLOWED_IMAGE_FORMATS, ".pdf"):
        raise ValidationError("Upload JPG, PNG, WEBP, or PDF only.")
    if value.size == 0 or value.size > MAX_EVIDENCE_BYTES:
        raise ValidationError("The evidence file must be between 1 byte and 5 MB.")
    file_obj = getattr(value, "file", value)
    try:
        file_obj.seek(0)
        if ext == ".pdf":
            if not file_obj.read(5) == b"%PDF-":
                raise ValidationError("The PDF file is invalid.")
        else:
            with Image.open(file_obj) as img:
                if img.format != ALLOWED_IMAGE_FORMATS[ext]:
                    raise ValidationError("Image content does not match its file type.")
                img.verify()
    except (OSError, ValueError, UnidentifiedImageError, SyntaxError):
        raise ValidationError("The selected evidence file is not a valid image or PDF.")
    finally:
        file_obj.seek(0)
