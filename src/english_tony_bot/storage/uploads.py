"""Best-effort archive of downloaded incoming bytes inside the data volume."""

import hashlib
import logging
import os
import re
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

logger = logging.getLogger(__name__)


def safe_filename(original: str) -> str:
    name = unicodedata.normalize("NFKC", original.replace("\\", "/").split("/")[-1])
    name = re.sub(r"[^\w.\-]", "_", name, flags=re.UNICODE).strip("._")
    stem, dot, extension = name.rpartition(".")
    if not dot:
        return name.encode("utf-8")[:160].decode("utf-8", errors="ignore") or "upload"
    stem = stem.encode("utf-8")[:120].decode("utf-8", errors="ignore")
    return f"{stem or 'upload'}.{extension[:12]}"


class UploadStore:
    def __init__(self, data_dir: Path, *, max_size_bytes: int, enabled: bool = True,
                 sensitive_values: tuple[str, ...] = ()):
        self.data_dir = data_dir
        self.max_size_bytes = max_size_bytes
        self.enabled = enabled
        self._sensitive_values = tuple(value for value in sensitive_values if value)

    def save(self, content: bytes, *, original_filename: str,
             mime_type: str) -> dict | None:
        if not self.enabled:
            return None
        if len(content) > self.max_size_bytes:
            logger.warning("Upload archive skipped: size limit exceeded")
            return None
        directory_fd = None
        filename = None
        created = False
        try:
            sha256 = hashlib.sha256(content).hexdigest()
            date = datetime.now(timezone.utc)
            directories = ["uploads", date.strftime("%Y"), date.strftime("%m"), date.strftime("%d")]
            archive_name = original_filename
            for secret in self._sensitive_values:
                archive_name = archive_name.replace(secret, "REDACTED")
            filename = f"{sha256[:12]}_{uuid4().hex[:12]}_{safe_filename(archive_name)}"
            # Resolve only the trusted data root. Walk child directories with
            # O_NOFOLLOW and dir_fd to reject symlinks, including replacement races.
            directory_fd = os.open(self.data_dir, os.O_RDONLY | os.O_DIRECTORY)
            for component in directories:
                try:
                    os.mkdir(component, mode=0o700, dir_fd=directory_fd)
                except FileExistsError:
                    pass
                child_fd = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory_fd)
                os.close(directory_fd)
                directory_fd = child_fd
            file_fd = os.open(filename, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                              0o600, dir_fd=directory_fd)
            created = True
            with os.fdopen(file_fd, "wb") as output:
                output.write(content)
                output.flush()
                os.fsync(output.fileno())
            os.fsync(directory_fd)
            return {
                "original_filename": original_filename,
                "stored_path": "/".join([*directories, filename]),
                "mime_type": mime_type,
                "size_bytes": len(content),
                "sha256": sha256,
            }
        except (OSError, ValueError) as error:
            if created and directory_fd is not None:
                try:
                    os.unlink(filename, dir_fd=directory_fd)
                except OSError:
                    pass
            logger.warning("Upload archive unavailable (%s)", type(error).__name__)
            return None
        finally:
            if directory_fd is not None:
                os.close(directory_fd)
