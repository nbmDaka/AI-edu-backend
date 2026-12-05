import posixpath
import re
from datetime import timedelta
from pathlib import Path

from django.core.files.storage import default_storage
from storages.backends.s3 import S3Storage

VIDEO_TYPES = {'.mp4': 'video/mp4', '.webm': 'video/webm'}
MAX_VIDEO_BYTES = 1024 ** 3
VIDEO_PART_BYTES = 8 * 1024 ** 2
VIDEO_UPLOAD_TTL = timedelta(hours=12)


def video_url(media_id):
    return f'/api/v1/media/videos/{media_id}/'


def video_name(filename):
    name = Path(filename.replace('\\', '/')).name
    suffix = Path(name).suffix
    return name[:255 - len(suffix)] + suffix if len(name) > 255 and len(suffix) <= 5 else name[:255]


def has_video_header(upload, content_type):
    header = upload.read(4096)
    upload.seek(0)
    if content_type == VIDEO_TYPES['.mp4']:
        return len(header) >= 12 and header[4:8] == b'ftyp'
    return header.startswith(b'\x1a\x45\xdf\xa3') and b'\x42\x82\x84webm' in header


def video_storage(filename):
    if not isinstance(default_storage, S3Storage):
        return None
    return default_storage.connection.meta.client, {
        'Bucket': default_storage.bucket_name,
        'Key': posixpath.join(default_storage.location, filename),
    }


def byte_range(value, size):
    """Return inclusive bounds for a single HTTP byte range."""
    match = re.fullmatch(r'bytes=(\d{0,19})-(\d{0,19})', value, flags=re.IGNORECASE | re.ASCII)
    if not match or not any(match.groups()):
        raise ValueError('Invalid byte range')
    first, last = match.groups()
    if not first and int(last) > 0:
        return max(0, size - int(last)), size - 1
    if first:
        start = int(first)
        end = min(size - 1, int(last)) if last else size - 1
        if start <= end:
            return start, end
    raise ValueError('Unsatisfiable byte range')
