"""The advertised module ZIP limit is the byte boundary used by the installer."""

import asyncio
import io
from zipfile import ZipFile

import pytest
from fastapi import UploadFile

from app.config import settings
from app.routers.system import meta
from app.services.module_upload import ModuleUploadError, install_module_upload


def archive(size: int) -> io.BytesIO:
    def build(padding: int) -> io.BytesIO:
        stream = io.BytesIO()
        with ZipFile(stream, "w") as out:
            out.writestr("config.json", '{"name":"sample","params":[]}')
            out.writestr("main.py", "async def run(params): return {'success': True}\n")
            out.writestr("padding.txt", b"-" * padding)
        stream.seek(0)
        return stream

    return build(size - len(build(0).getvalue()))


@pytest.mark.parametrize("limit", [5, 20])
async def test_meta_matches_byte_limit(limit, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "upload_max_mb", limit)
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "modules_dir", tmp_path / "modules")
    await asyncio.to_thread(settings.modules_dir.mkdir)
    advertised = (await meta()).model_dump()["upload_max_mb"]
    assert advertised == limit
    raw = await asyncio.to_thread(archive, advertised * 1024 * 1024)
    assert len(raw.getbuffer()) == limit * 1024 * 1024
    key, _ = await install_module_upload(UploadFile(raw, filename="sample.zip"), "sample", False)
    assert key == "sample"
    raw.write(b"+")
    raw.seek(0)
    with pytest.raises(ModuleUploadError, match=f"超过 {limit} MB 上传限制"):
        await install_module_upload(UploadFile(raw, filename="extra.zip"), "extra", False)
    assert not list(tmp_path.glob("module-upload-*.zip"))
