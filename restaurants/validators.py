import uuid
from pathlib import Path
from zoneinfo import available_timezones

from django.core.exceptions import ValidationError
from django.core.validators import RegexValidator
from PIL import Image

MAX_UPLOAD_BYTES = 5 * 1024 * 1024  # 5 MB
# A small file can unpack into a huge picture and use up the memory.
MAX_PIXELS = 50_000_000

# File extension -> the real types Pillow may find inside the file.
# MPO is a normal JPG with extra pictures inside; some phones save it.
ALLOWED_IMAGES = {
    '.jpg': {'JPEG', 'MPO'},
    '.jpeg': {'JPEG', 'MPO'},
    '.png': {'PNG'},
    '.webp': {'WEBP'},
}

# \Z means the very end of the text. "$" would also allow a final new line.
validate_hex_color = RegexValidator(
    r'^#[0-9A-Fa-f]{6}\Z', 'Enter a hex colour, for example #1A2B3C.'
)


def validate_timezone(value):
    if value not in available_timezones():
        raise ValidationError('Enter a valid timezone, for example Asia/Kathmandu.')


def validate_image_upload(file):
    """Allow only real JPG, PNG or WebP pictures of a sensible size."""
    if getattr(file, '_committed', False):
        return  # Saved and checked earlier; this is not a new upload.

    if file.size > MAX_UPLOAD_BYTES:
        raise ValidationError('The image must be 5 MB or smaller.')

    allowed_types = ALLOWED_IMAGES.get(Path(file.name).suffix.lower())
    if allowed_types is None:
        raise ValidationError('Upload a JPG, PNG or WebP image.')

    # The name can lie, so open the file to find out what it really is.
    try:
        file.seek(0)
        image = Image.open(file, formats=['JPEG', 'PNG', 'WEBP'])
        real_type = image.format
        width, height = image.size
        image.verify()
    except Exception:  # Pillow raises many error types for broken files.
        raise ValidationError('Upload a JPG, PNG or WebP image.')
    finally:
        file.seek(0)  # Go back to the start, so the whole file is saved.

    if real_type not in allowed_types:
        raise ValidationError('The file extension does not match the image type.')
    if width * height > MAX_PIXELS:
        raise ValidationError('The image has too many pixels.')


def _random_name(folder, filename):
    # Keep only the extension, which validate_image_upload has checked.
    return f'{folder}/{uuid.uuid4().hex}{Path(filename).suffix.lower()}'


def logo_path(instance, filename):
    return _random_name('logos', filename)


def gallery_path(instance, filename):
    return _random_name('gallery', filename)


def table_photo_path(instance, filename):
    return _random_name('tables', filename)
