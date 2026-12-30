"""Secure installation of uploaded module ZIP archives and module directory removal."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import secrets
import shutil
import stat
import uuid
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import BinaryIO, Protocol

from ..config import settings
from ..module_loader import (
    MODULE_KEY_PATTERN,
    ModuleConfig,
    ModuleConfigError,
    parse_config_file,
    validate_module_key,
)
from .icon_policy import IconPolicyError, validate_file_extension_format
from .module_directories import directory_changes, finish_before_cancel
from .remote_url import RemoteUrlError, normalize_remote_url

logger = logging.getLogger(__name__)

MAX_FILES = 500
MAX_TOTAL_UNCOMPRESSED = 64 * 1024 * 1024
MAX_SINGLE_UNCOMPRESSED = 24 * 1024 * 1024
UPLOAD_MARKER_PREFIX = "module_upload:"
UPLOAD_TOKEN = re.compile(r"[0-9a-f]{32}")


class ModuleUploadError(ValueError):
    pass


def _close_quietly(handle: BinaryIO) -> None:
    try:
        handle.close()
    except OSError:
        logger.debug("关闭模块上传临时文件失败", exc_info=True)


class UploadedArchive(Protocol):
    filename: str | None
    file: BinaryIO


@dataclass(frozen=True)
class ArchiveContents:
    key: str
    prefix: tuple[str, ...]
    files: list[tuple[zipfile.ZipInfo, PurePosixPath]]


def _sanitize_key(raw: str) -> str:
    candidate = re.sub(r"[^A-Za-z0-9_-]+", "-", raw.strip()).strip("-_").lower()
    candidate = candidate[:70].strip("-_")
    if not candidate:
        candidate = "module-" + secrets.token_hex(4)
    if not candidate[0].isalnum():
        candidate = "m-" + candidate
    if not MODULE_KEY_PATTERN.fullmatch(candidate):
        raise ModuleUploadError("无法从压缩包推断合法的模块标识，请在上传时手动填写模块标识")
    return candidate


def _safe_rel_path(name: str) -> PurePosixPath:
    normalized = name.replace("\\", "/")
    if "\x00" in normalized:
        raise ModuleUploadError("压缩包中包含非法文件名")
    path = PurePosixPath(normalized)
    if path.is_absolute() or any(part in {"..", ""} for part in path.parts):
        raise ModuleUploadError(f"压缩包中包含非法路径：{name}")
    if path.parts and re.match(r"^[A-Za-z]:", path.parts[0]):
        raise ModuleUploadError(f"压缩包中包含绝对路径：{name}")
    return path


def _validate_archive(zf: zipfile.ZipFile) -> list[tuple[zipfile.ZipInfo, PurePosixPath]]:
    infos = zf.infolist()
    if len(infos) > MAX_FILES:
        raise ModuleUploadError(f"压缩包文件数量超过限制（最多 {MAX_FILES} 个）")

    files: list[tuple[zipfile.ZipInfo, PurePosixPath]] = []
    total_size = 0
    for info in infos:
        raw_name = info.filename
        if raw_name.endswith("/") or info.is_dir():
            continue
        name = raw_name.replace("\\", "/")
        if name.startswith("__MACOSX/") or name.endswith("/.DS_Store") or name == ".DS_Store":
            continue
        path = _safe_rel_path(name)
        mode = info.external_attr >> 16
        if stat.S_ISLNK(mode):
            raise ModuleUploadError(f"压缩包中不允许包含符号链接：{name}")
        if info.file_size > MAX_SINGLE_UNCOMPRESSED:
            raise ModuleUploadError(f"压缩包中单个文件过大：{name}")
        total_size += info.file_size
        if total_size > MAX_TOTAL_UNCOMPRESSED:
            raise ModuleUploadError("压缩包解压后总大小超过 64 MB 限制")
        files.append((info, path))

    if not files:
        raise ModuleUploadError("压缩包为空或只包含目录")

    config_candidates = [item for item in files if item[1].name == "config.json"]
    if not config_candidates:
        raise ModuleUploadError("压缩包中缺少 config.json")
    if len(config_candidates) > 1:
        raise ModuleUploadError("一个压缩包只能包含一个签到模块（检测到多个 config.json）")
    config_info, config_path = config_candidates[0]
    prefix_parts = config_path.parent.parts
    if len(prefix_parts) > 1:
        raise ModuleUploadError("config.json 必须位于压缩包根目录或一级子目录中")

    main_rel = PurePosixPath(*prefix_parts, "main.py")
    if not any(path == main_rel for _, path in files):
        raise ModuleUploadError("模块根目录中缺少 main.py")

    return files


def inspect_archive(
    stream: BinaryIO, filename: str, requested_name: str | None,
) -> ArchiveContents:
    """Read the seekable multipart spool before consulting the directory mapping."""
    if not filename.lower().endswith(".zip"):
        raise ModuleUploadError("目前仅支持上传 .zip 格式的模块压缩包")
    size = stream.seek(0, os.SEEK_END)
    if not size:
        raise ModuleUploadError("上传的文件为空")
    if size > settings.upload_max_mb * 1024 * 1024:
        raise ModuleUploadError(f"压缩包超过 {settings.upload_max_mb} MB 上传限制")
    try:
        with zipfile.ZipFile(stream) as zf:
            files = _validate_archive(zf)
    except zipfile.BadZipFile as exc:
        raise ModuleUploadError("上传的文件不是有效的 ZIP 压缩包") from exc
    prefix = next(path.parent.parts for _, path in files if path.name == "config.json")
    if requested_name and requested_name.strip():
        key = validate_module_key(requested_name.strip())
    else:
        key = _sanitize_key(prefix[-1] if prefix else Path(filename).stem)
    return ArchiveContents(key, prefix, files)


def _check_destination(key: str, target: Path, overwrite: bool) -> None:
    physical_directory = target.name
    key_directory = target.parent / key
    if target.is_symlink() or (target.exists() and not target.is_dir()):
        raise ModuleUploadError("目标路径不是有效的模块目录")
    if physical_directory != key and key_directory.exists():
        if not target.exists():
            raise ModuleUploadError(
                f"检测到 key 目录 modules/{key} 仍存在，但物理目录 "
                f"modules/{physical_directory} 不存在；请先清理残留目录"
            )
        raise ModuleUploadError(
            f"模块标识「{key}」与物理目录「{physical_directory}」同时存在，"
            "请先清理冲突目录"
        )
    if target.exists() and not overwrite:
        raise ModuleUploadError(f"模块标识「{key}」已存在。如需覆盖，请勾选“覆盖同名模块”。")


def _extract_archive_files(zf: zipfile.ZipFile, files, prefix_parts, temp_root: Path) -> None:
    resolved_root = temp_root.resolve()
    extracted_total = 0
    for info, path in files:
        if path.parts[: len(prefix_parts)] != prefix_parts:
            continue
        relative_parts = path.parts[len(prefix_parts) :]
        if not relative_parts:
            continue
        destination = (temp_root / Path(*relative_parts)).resolve()
        if resolved_root not in destination.parents:
            raise ModuleUploadError("压缩包路径校验失败")
        destination.parent.mkdir(parents=True, exist_ok=True)
        try:
            with zf.open(info) as source, destination.open("wb") as output:
                while True:
                    chunk = source.read(1024 * 1024)
                    if not chunk:
                        break
                    extracted_total += len(chunk)
                    if extracted_total > MAX_TOTAL_UNCOMPRESSED:
                        raise ModuleUploadError("压缩包解压后总大小超过 64 MB 限制")
                    output.write(chunk)
        except (RuntimeError, zipfile.BadZipFile, OSError) as exc:
            raise ModuleUploadError(f"解压文件失败：{info.filename}（{exc}）") from exc


def _validate_extracted_module(temp_root: Path) -> ModuleConfig:
    if not (temp_root / "config.json").is_file():
        raise ModuleUploadError("解压后未找到 config.json")
    if not (temp_root / "main.py").is_file():
        raise ModuleUploadError("解压后未找到 main.py")
    config = parse_config_file(temp_root / "config.json", strict_icon=True)
    if config.icon.startswith(("http://", "https://")):
        try:
            normalize_remote_url(config.icon, field_label="模块图标")
        except RemoteUrlError as exc:
            raise ModuleUploadError(str(exc)) from exc
    elif not config.icon.startswith("data:"):
        icon_path = temp_root / config.icon.removeprefix("./")
        try:
            icon_path = icon_path.resolve()
            if temp_root.resolve() not in icon_path.parents:
                raise ModuleUploadError("模块图标路径非法")
            data = icon_path.read_bytes() if icon_path.is_file() else None
            if data is not None:
                if len(data) > 64 * 1024:
                    raise ModuleUploadError("图标文件过大")
                validate_file_extension_format(icon_path.suffix, data)
        except IconPolicyError as exc:
            raise ModuleUploadError(str(exc)) from exc
    return config


@dataclass(frozen=True)
class StagedModule:
    """Keep new and previous trees on the same filesystem until commit is known."""

    target: Path
    token: str

    @classmethod
    def create(cls, directory: str) -> StagedModule:
        if validate_module_key(directory) != directory:
            raise ModuleUploadError("模块物理目录名不能包含首尾空格")
        return cls(settings.modules_dir / directory, uuid.uuid4().hex)

    @property
    def stage(self) -> Path:
        return self.target.parent / f".upload-{self.token}-{self.target.name}"

    @property
    def marker(self) -> str:
        return UPLOAD_MARKER_PREFIX + self.token

    def extract(self, stream: BinaryIO, archive: ArchiveContents) -> ModuleConfig:
        self.stage.mkdir(mode=0o700, parents=True)
        payload = self.stage / "new"
        payload.mkdir()
        with zipfile.ZipFile(stream) as zf:
            _extract_archive_files(zf, archive.files, archive.prefix, payload)
        stream.seek(0, os.SEEK_END)
        config = _validate_extracted_module(payload)
        if config.directory_name and config.directory_name != self.target.name:
            raise ModuleUploadError(
                f"directory_name={config.directory_name} 与实际目录 {self.target.name} 不一致"
            )
        return config

    def publish(self, key: str, overwrite: bool) -> None:
        _check_destination(key, self.target, overwrite)
        if self.target.exists():
            os.replace(self.target, self.stage / "old")
        else:
            (self.stage / "creating").touch()
        os.replace(self.stage / "new", self.target)

    def finish(self, committed: bool) -> None:
        """Rollback is restartable even if interrupted between the two renames."""
        if not self.stage.exists():
            return
        old, new = self.stage / "old", self.stage / "new"
        if not committed:
            if old.exists() or (self.stage / "creating").exists():
                if self.target.exists() and not new.exists():
                    os.replace(self.target, new)
                if old.exists():
                    if self.target.exists():
                        raise OSError("模块目录发生变化，无法安全恢复备份")
                    os.replace(old, self.target)
        # Never interpret a partially removed tree as an unfinished publication.
        retired = self.target.parent / f".upload-clean-{self.token}"
        os.replace(self.stage, retired)
        shutil.rmtree(retired)


def recover_staged_directories(committed: dict[str, str]) -> None:
    """Only handle our own transaction directories, before the first startup scan."""
    root = settings.modules_dir
    if not root.is_dir():
        return
    for path in list(root.iterdir()):
        if not path.name.startswith(".upload-") or path.is_symlink() or not path.is_dir():
            continue
        token, _, directory = path.name.removeprefix(".upload-").partition("-")
        if token == "clean" and UPLOAD_TOKEN.fullmatch(directory):
            try:
                shutil.rmtree(path)
            except OSError:
                logger.exception("暂存目录已退出安装流程，将在下次启动时清理：%s", path)
            continue
        if UPLOAD_TOKEN.fullmatch(token) and MODULE_KEY_PATTERN.fullmatch(directory):
            staged = StagedModule(root / directory, token)
            staged.finish(committed.get(staged.marker) == directory)


def _install_zip_sync(
    zip_path: Path,
    zip_filename: str,
    requested_name: str | None,
    overwrite: bool,
    directory_name: str | None = None,
) -> tuple[str, ModuleConfig]:
    """Filesystem-only installer for callers without a module catalog."""
    stream = zip_path.open("rb")
    try:
        archive = inspect_archive(stream, zip_filename, requested_name)
        staged = StagedModule.create(directory_name or archive.key)
        installed = False
        try:
            config = staged.extract(stream, archive)
            staged.publish(archive.key, overwrite)
            installed = True
            return archive.key, config
        finally:
            staged.finish(installed)
    finally:
        _close_quietly(stream)


async def install_module_upload(
    upload: UploadedArchive,
    requested_name: str | None,
    overwrite: bool,
    directory_name: str | None = None,
) -> tuple[str, ModuleConfig]:
    """Filesystem-only compatibility entry point. API uploads use install_and_sync."""
    archive = await finish_before_cancel(asyncio.to_thread(
        inspect_archive, upload.file, upload.filename or "module.zip", requested_name,
    ))
    staged = StagedModule.create(directory_name or archive.key)
    async with directory_changes.mutation():
        installed = False
        try:
            config = await finish_before_cancel(asyncio.to_thread(staged.extract, upload.file, archive))
            await finish_before_cancel(asyncio.to_thread(staged.publish, archive.key, overwrite))
            installed = True
            return archive.key, config
        finally:
            await finish_before_cancel(asyncio.to_thread(staged.finish, installed))


def remove_module_directory(key: str) -> bool:
    key = validate_module_key(key)
    modules_dir = settings.modules_dir.resolve()
    target = (modules_dir / key).resolve()
    if target.parent != modules_dir:
        raise ModuleUploadError("模块路径非法，拒绝删除")
    original = modules_dir / key
    if original.is_symlink():
        original.unlink()
        return True
    if not target.exists():
        return False
    if not target.is_dir():
        raise ModuleUploadError("目标路径不是模块目录，拒绝删除")
    shutil.rmtree(target)
    return True


def module_directory_exists(key: str) -> bool:
    try:
        validate_module_key(key)
    except ModuleConfigError:
        return False
    return (settings.modules_dir / key).is_dir()
