"""Хранилище второго воркера: файлы главного сервера через rsync.

Главный сервер в тестах — соседняя папка: rsync между папками ходит теми же
ключами, что и по ssh, а сети тесту не нужно.
"""

import shutil

import pytest

from src.core.config import Settings
from src.storage.s3 import LocalStorage, RemoteStorage, make_storage

pytestmark = pytest.mark.skipif(shutil.which("rsync") is None, reason="нет rsync")


@pytest.fixture
def main(tmp_path):
    root = tmp_path / "main"
    root.mkdir()
    return root


@pytest.fixture
def store(tmp_path, main) -> RemoteStorage:
    cfg = Settings(_env_file=None, storage_backend="local", storage_dir=tmp_path / "copy")
    s = RemoteStorage(cfg, remote=str(main))
    s.ensure_bucket()
    return s


def test_upload_lands_on_the_main_server_with_its_folders(store, main, tmp_path):
    src = tmp_path / "result.mp4"
    src.write_bytes(b"video")
    store.upload_sync(src, "results/2026/12/03/job/result.mp4")
    assert (main / "results/2026/12/03/job/result.mp4").read_bytes() == b"video"
    assert not list(main.rglob("*.part")) and not list(main.rglob(".rsync-partial"))


def test_download_takes_the_file_from_the_main_server(store, main, tmp_path):
    (main / "sources/job").mkdir(parents=True)
    (main / "sources/job/source.mp4").write_bytes(b"source")
    out = store.download_sync("sources/job/source.mp4", tmp_path / "work" / "source.mp4")
    assert out.read_bytes() == b"source"


def test_download_sees_a_file_replaced_on_the_main_server(store, main, tmp_path):
    """Склейка частей исходника перезаписывает ключ — копия не должна врать."""
    (main / "sources/job").mkdir(parents=True)
    file = main / "sources/job/source.mp4"
    file.write_bytes(b"part")
    store.download_sync("sources/job/source.mp4", tmp_path / "a.mp4")
    file.write_bytes(b"whole video")
    assert store.download_sync("sources/job/source.mp4", tmp_path / "b.mp4").read_bytes() == b"whole video"


def test_missing_file_is_a_missing_file_not_a_network_error(store, tmp_path):
    with pytest.raises(FileNotFoundError):
        store.download_sync("sources/none/source.mp4", tmp_path / "x.mp4")
    assert store.exists_sync("sources/none/source.mp4") is False


def test_exists_asks_the_main_server_not_the_copy(store, main, tmp_path):
    src = tmp_path / "f.bin"
    src.write_bytes(b"1")
    store.upload_sync(src, "sources/job/part0.mp4")
    assert store.exists_sync("sources/job/part0.mp4") is True
    (main / "sources/job/part0.mp4").unlink()
    assert store.exists_sync("sources/job/part0.mp4") is False


def test_delete_removes_one_file_and_spares_its_neighbours(store, main, tmp_path):
    src = tmp_path / "f.bin"
    src.write_bytes(b"1")
    store.upload_sync(src, "sources/job/part0.mp4")
    store.upload_sync(src, "sources/job/source.mp4")
    store.delete_sync("sources/job/part0.mp4")
    assert not (main / "sources/job/part0.mp4").exists()
    assert (main / "sources/job/source.mp4").exists()
    store.delete_sync("sources/job/part0.mp4")  # второй раз — не ошибка
    store.delete_sync("sources/never/was.mp4")  # и папки, которой нет, тоже


def test_key_cannot_leave_the_storage(store, tmp_path):
    with pytest.raises(ValueError):
        store.exists_sync("../../etc/passwd")


def test_unreachable_main_server_is_an_error_after_retries(store, tmp_path, monkeypatch):
    monkeypatch.setattr("src.storage.s3.time.sleep", lambda _: None)
    store.remote = "nobody@127.0.0.1:"
    monkeypatch.setenv("RSYNC_RSH", "false")  # «ssh», который сразу падает
    with pytest.raises(OSError):
        store.exists_sync("sources/job/source.mp4")


def test_locked_rsync_reports_a_missing_file_its_own_way(store, tmp_path, monkeypatch):
    """`rrsync` на главном сервере: «нет файла» приходит кодом обрыва связи."""
    import subprocess

    def fake(cmd, **kw):
        return subprocess.CompletedProcess(
            cmd, 12, "",
            "/usr/bin/rrsync error: post-realpath open failed (race detected): "
            "sources/j/a.mp4 No such file or directory\nrsync: connection unexpectedly closed",
        )

    monkeypatch.setattr("src.storage.s3.subprocess.run", fake)
    monkeypatch.setattr("src.storage.s3.time.sleep", lambda _: pytest.fail("повтор не нужен"))
    assert store.exists_sync("sources/j/a.mp4") is False
    with pytest.raises(FileNotFoundError):
        store.download_sync("sources/j/a.mp4", tmp_path / "a.mp4")


def test_backend_is_chosen_by_the_service_environment(tmp_path, monkeypatch):
    cfg = Settings(_env_file=None, storage_backend="local", storage_dir=tmp_path)
    monkeypatch.delenv("STORAGE_REMOTE", raising=False)
    assert type(make_storage(cfg)) is LocalStorage
    monkeypatch.setenv("STORAGE_REMOTE", "reelbot-main:")
    made = make_storage(cfg)
    assert type(made) is RemoteStorage and made.remote == "reelbot-main:"
