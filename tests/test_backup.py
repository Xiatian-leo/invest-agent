"""invest backup：把不进 git 的状态打包，默认不带 .env，按 --keep 清理旧份。"""
import zipfile
from types import SimpleNamespace

import pytest

from invest_agent.cli import _backup


def _prepare(root):
    (root / "data" / "nav").mkdir(parents=True)
    (root / "data" / "nav" / "history.json").write_text('{"161725": {}}', encoding="utf-8")
    (root / "journal" / "2026-12-25").mkdir(parents=True)
    (root / "journal" / "2026-12-25" / "run.json").write_text("{}", encoding="utf-8")
    (root / "config.toml").write_text("[email]", encoding="utf-8")
    (root / "portfolio.toml").write_text("[account]", encoding="utf-8")
    (root / ".env").write_text("SMTP_PASSWORD=secret", encoding="utf-8")


def _names(settings):
    (zip_path,) = (settings.root / "backups").glob("invest-backup-*.zip")
    return zipfile.ZipFile(zip_path).namelist()


def test_backup_zips_state_without_env(settings, capsys):
    _prepare(settings.root)
    assert _backup(SimpleNamespace(keep=10, with_env=False), settings) == 0
    names = _names(settings)
    assert "config.toml" in names and "portfolio.toml" in names
    assert "data/nav/history.json" in names and "journal/2026-12-25/run.json" in names
    assert ".env" not in names  # 密钥默认不进备份
    assert "备份" in capsys.readouterr().out


def test_backup_can_include_env(settings):
    _prepare(settings.root)
    assert _backup(SimpleNamespace(keep=10, with_env=True), settings) == 0
    assert ".env" in _names(settings)


def test_backup_prunes_oldest_copies(settings):
    _prepare(settings.root)
    backups = settings.root / "backups"
    backups.mkdir()
    for name in ("invest-backup-20260101-000000.zip", "invest-backup-20260202-000000.zip"):
        (backups / name).write_bytes(b"old")
    assert _backup(SimpleNamespace(keep=2, with_env=False), settings) == 0
    assert not (backups / "invest-backup-20260101-000000.zip").exists()  # 最旧的删掉
    assert (backups / "invest-backup-20260202-000000.zip").exists()  # 留下 2 份


def test_backup_rejects_bad_keep(settings):
    _prepare(settings.root)
    assert _backup(SimpleNamespace(keep=0, with_env=False), settings) == 2


def test_backup_failure_leaves_no_partial_zip(settings):
    _prepare(settings.root)
    bad = settings.root / "data" / "nav" / "unreadable.json"
    bad.write_text("{}", encoding="utf-8")
    bad.chmod(0)
    try:
        with pytest.raises(PermissionError):
            _backup(SimpleNamespace(keep=10, with_env=False), settings)
    finally:
        bad.chmod(0o644)  # 还原权限，别卡住 tmp_path 清理
    assert not list((settings.root / "backups").glob("invest-backup-*"))  # 半截 zip 不冒充备份


def test_backup_prune_never_deletes_fresh_zip(settings):
    _prepare(settings.root)
    backups = settings.root / "backups"
    backups.mkdir()
    (backups / "invest-backup-20990101-000000.zip").write_bytes(b"future")  # 时钟回拨出的"更新"文件
    assert _backup(SimpleNamespace(keep=1, with_env=False), settings) == 0
    assert not (backups / "invest-backup-20990101-000000.zip").exists()
    assert len(list(backups.glob("invest-backup-*.zip"))) == 1  # 只剩刚生成的这份


def test_backup_empty_root_reports_and_cleans_up(settings, capsys):
    assert _backup(SimpleNamespace(keep=10, with_env=False), settings) == 1  # 什么源都没有
    assert not list((settings.root / "backups").glob("invest-backup-*"))  # 空 zip 也不留
    assert "没备上" in capsys.readouterr().out
