import stat
import shutil
from contextlib import nullcontext
from os import PathLike
from pathlib import Path
from typing import BinaryIO, cast
from zipfile import ZipFile, BadZipFile, ZipInfo

from rest_framework.exceptions import ValidationError


# -------------------------
# 可按你们安全规范调整
# -------------------------
MAX_FILES = 1000
MAX_SINGLE_FILE_SIZE = 1 * 1024 * 1024 * 1024  # 1GB
MAX_TOTAL_SIZE = 2 * 1024 * 1024 * 1024        # 2GB
MAX_COMPRESSION_RATIO = 100                   # 解压 / 压缩


class ZipSecurityError(ValidationError):
    pass


# -------------------------
# 工具函数
# -------------------------
def _is_symlink(zip_info: ZipInfo) -> bool:
    return stat.S_ISLNK(zip_info.external_attr >> 16)


def _is_safe_path(base_dir: Path, target: Path) -> bool:
    try:
        return target.resolve().is_relative_to(base_dir.resolve())
    except AttributeError:
        # Python < 3.9
        return str(target.resolve()).startswith(str(base_dir.resolve()))


def _verify_signature(zip_path: Path, sig_path: Path, public_key_pem: bytes) -> None:
    """
    示例：RSA + SHA256
    你可以替换成你们自己的验签逻辑
    """
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding
    from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey

    data = zip_path.read_bytes()
    signature = sig_path.read_bytes()

    public_key = cast(RSAPublicKey, serialization.load_pem_public_key(public_key_pem))

    public_key.verify(
        signature,
        data,
        padding.PKCS1v15(),
        hashes.SHA256(),
    )


def validate_zip_file(
    zip_file: str | PathLike[str] | BinaryIO | ZipFile,
    *,
    max_files: int = MAX_FILES,
    max_single_file_size: int = MAX_SINGLE_FILE_SIZE,
    max_total_size: int = MAX_TOTAL_SIZE,
    max_compression_ratio: float = MAX_COMPRESSION_RATIO,
) -> list[ZipInfo]:
    """Validate a ZIP path, binary stream or open ZipFile without extracting it."""
    try:
        archive = nullcontext(zip_file) if isinstance(zip_file, ZipFile) else ZipFile(zip_file)
        with archive as zf:
            infos = zf.infolist()
            if len(infos) > max_files:
                raise ZipSecurityError("Too many files in zip")

            total_size = 0
            names = set()
            for info in infos:
                name = info.filename
                if name.startswith(("/", "\\")):
                    raise ZipSecurityError(f"Absolute path not allowed: {name}")
                if ".." in Path(name).parts:
                    raise ZipSecurityError(f"Path traversal detected: {name}")
                if _is_symlink(info):
                    raise ZipSecurityError(f"Symlink not allowed: {name}")
                if name in names:
                    raise ZipSecurityError(f"Duplicate file in zip: {name}")
                names.add(name)
                if info.file_size > max_single_file_size:
                    raise ZipSecurityError(f"File too large: {name}")
                total_size += info.file_size
                if total_size > max_total_size:
                    raise ZipSecurityError("Total extracted size exceeded")
                if info.file_size and not info.compress_size:
                    raise ZipSecurityError(f"Invalid compressed size: {name}")
                if info.compress_size:
                    ratio = info.file_size / info.compress_size
                    if ratio > max_compression_ratio:
                        raise ZipSecurityError(
                            f"Suspicious compression ratio ({ratio:.1f}): {name}"
                        )
            return infos
    except BadZipFile as exc:
        raise ZipSecurityError("Invalid zip file") from exc


def safe_extract_zip(
    zip_path: str | PathLike[str],
    extract_dir: str | PathLike[str],
    zip_sign_path: str | PathLike[str] | None = None,
    *,
    public_key_pem: bytes | None = None,
) -> None:
    """
    安全解压 zip

    :param zip_path: zip 文件路径
    :param extract_dir: 解压目标目录
    :param zip_sign_path: 可选，zip 签名文件路径
    :param public_key_pem: 可选，验签用公钥
    """

    zip_path = Path(zip_path)
    extract_dir = Path(extract_dir)
    extract_dir.mkdir(parents=True, exist_ok=True)

    # 1️⃣ 签名校验
    if zip_sign_path:
        if not public_key_pem:
            raise ZipSecurityError("Signature provided but public key missing")

        _verify_signature(
            zip_path,
            Path(zip_sign_path),
            public_key_pem,
        )

    try:
        with ZipFile(zip_path) as zf:
            infos = validate_zip_file(zf)

            for info in infos:
                name = info.filename

                # 7️⃣ 最终路径校验
                target_path = extract_dir / name
                if not _is_safe_path(extract_dir, target_path):
                    raise ZipSecurityError(f"Unsafe extract path: {name}")

                # 8️⃣ 解压（手动）
                if info.is_dir():
                    target_path.mkdir(parents=True, exist_ok=True)
                else:
                    target_path.parent.mkdir(parents=True, exist_ok=True)
                    with zf.open(info) as src, open(target_path, "wb") as dst:
                        shutil.copyfileobj(src, dst)

    except BadZipFile:
        raise ZipSecurityError("Invalid zip file")
