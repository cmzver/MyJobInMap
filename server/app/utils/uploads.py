"""Общие утилиты безопасной валидации и потокового чтения загружаемых файлов."""

import os
from pathlib import Path
from typing import Optional

from fastapi import HTTPException, UploadFile

MAX_DOCUMENT_BYTES = 20 * 1024 * 1024  # 20 МБ
MAX_AVATAR_BYTES = 5 * 1024 * 1024  # 5 МБ
MAX_PHOTO_BYTES = 10 * 1024 * 1024  # 10 МБ
MAX_CHAT_ATTACHMENT_BYTES = 10 * 1024 * 1024  # 10 МБ

# Явно запрещённые активные/исполняемые форматы
BLOCKED_EXTENSIONS = frozenset(
    {
        ".html",
        ".htm",
        ".xhtml",
        ".svg",
        ".svgz",
        ".js",
        ".mjs",
        ".cjs",
        ".php",
        ".phtml",
        ".py",
        ".sh",
        ".bash",
        ".bat",
        ".cmd",
        ".ps1",
        ".exe",
        ".dll",
        ".msi",
        ".vbs",
        ".jar",
    }
)

DOCUMENT_ALLOWED_EXTENSIONS: dict[str, str] = {
    ".pdf": "application/pdf",
    ".doc": "application/msword",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xls": "application/vnd.ms-excel",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".csv": "text/csv",
    ".txt": "text/plain",
    ".rtf": "application/rtf",
    ".odt": "application/vnd.oasis.opendocument.text",
    ".ods": "application/vnd.oasis.opendocument.spreadsheet",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".zip": "application/zip",
}

CHAT_ALLOWED_EXTENSIONS: dict[str, str] = {
    **DOCUMENT_ALLOWED_EXTENSIONS,
    ".gif": "image/gif",
    ".mp3": "audio/mpeg",
    ".ogg": "audio/ogg",
    ".wav": "audio/wav",
    ".m4a": "audio/mp4",
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
}


def read_bounded(
    upload: UploadFile, max_bytes: int, *, status_code: int = 413, label: str = "Файл"
) -> bytes:
    """Прочитать не более ``max_bytes + 1`` байт, не загружая гигантский файл в RAM."""
    chunk = upload.file.read(max_bytes + 1)
    if len(chunk) > max_bytes:
        limit_mb = max(1, max_bytes // (1024 * 1024))
        raise HTTPException(
            status_code=status_code,
            detail=f"{label} слишком большой (макс. {limit_mb} МБ)",
        )
    if len(chunk) == 0:
        raise HTTPException(status_code=400, detail=f"{label} пустой")
    return chunk


def validate_image_magic(content: bytes, extension: str) -> None:
    """Проверить сигнатуру (magic bytes) изображения."""
    ext = extension.lower()
    if ext in {".jpg", ".jpeg"}:
        if not content.startswith(b"\xff\xd8\xff"):
            raise HTTPException(
                status_code=400, detail="Файл не является корректным JPEG"
            )
    elif ext == ".png":
        if not content.startswith(b"\x89PNG\r\n\x1a\n"):
            raise HTTPException(
                status_code=400, detail="Файл не является корректным PNG"
            )
    elif ext == ".webp":
        if not (
            len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP"
        ):
            raise HTTPException(
                status_code=400, detail="Файл не является корректным WEBP"
            )
    elif ext == ".gif":
        if not (content.startswith(b"GIF87a") or content.startswith(b"GIF89a")):
            raise HTTPException(
                status_code=400, detail="Файл не является корректным GIF"
            )
    else:
        raise HTTPException(
            status_code=400, detail="Поддерживаются только JPG, PNG, WEBP и GIF"
        )


def _check_magic_for_known_ext(ext: str, content: bytes) -> None:
    if ext in {".jpg", ".jpeg", ".png", ".webp", ".gif"}:
        validate_image_magic(content, ext)
    elif ext == ".pdf":
        if not content.lstrip()[:5].startswith(b"%PDF-"):
            raise HTTPException(
                status_code=400, detail="Файл не является корректным PDF"
            )
    elif ext in {".zip", ".docx", ".xlsx", ".odt", ".ods"}:
        if not content.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")):
            raise HTTPException(
                status_code=400,
                detail=f"Содержимое файла не соответствует формату {ext}",
            )


def validate_document_upload(
    filename: Optional[str], content: bytes
) -> tuple[str, str]:
    """Проверить расширение и сигнатуру документа адреса. Возвращает (ext, safe_mime)."""
    ext = Path(filename or "").suffix.lower()
    if ext in BLOCKED_EXTENSIONS or ext not in DOCUMENT_ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=(
                "Недопустимый тип файла. Разрешены: PDF, DOC/DOCX, XLS/XLSX, CSV, "
                "TXT, RTF, ODT/ODS, JPG, PNG, WEBP, ZIP"
            ),
        )
    _check_magic_for_known_ext(ext, content)
    return ext, DOCUMENT_ALLOWED_EXTENSIONS[ext]


def validate_chat_attachment(
    filename: Optional[str], content: bytes
) -> tuple[str, str]:
    """Проверить расширение и сигнатуру вложения чата. Возвращает (ext, safe_mime)."""
    ext = Path(filename or "").suffix.lower()
    if ext in BLOCKED_EXTENSIONS or ext not in CHAT_ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail="Недопустимый тип вложения (HTML, SVG и исполняемые файлы запрещены)",
        )
    _check_magic_for_known_ext(ext, content)
    return ext, CHAT_ALLOWED_EXTENSIONS[ext]


def is_within_directory(base_dir: str | Path, target_path: str | Path) -> bool:
    """Надёжная проверка, что ``target_path`` лежит строго внутри ``base_dir``."""
    base_real = os.path.realpath(str(base_dir))
    target_real = os.path.realpath(str(target_path))
    try:
        return os.path.commonpath([base_real, target_real]) == base_real
    except ValueError:
        return False
