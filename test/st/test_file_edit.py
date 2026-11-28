#!/usr/bin/env python3
"""file_edit 共享安全写工具测试。"""
from src.utils import file_edit


def test_safe_update_and_upsert_kv(tmp_path):
    path = tmp_path / "sysctl.conf"
    path.write_text("# c\nnet.core.somaxconn = 1\n")

    def updater(content):
        content = file_edit.upsert_kv(content, "net.core.somaxconn", 65535)
        content = file_edit.upsert_kv(content, "net.core.wmem_max", 21299200)
        return content

    assert file_edit.safe_update(str(path), updater, lock_name="test-sysctl") is True
    text = path.read_text()
    assert text.count("net.core.somaxconn") == 1
    assert "net.core.somaxconn = 65535" in text
    assert text.count("net.core.wmem_max") == 1


def test_remove_kv(tmp_path):
    path = tmp_path / "sysctl.conf"
    path.write_text("net.core.somaxconn = 1\nother = 2\n")
    file_edit.safe_update(
        str(path), lambda content: file_edit.remove_kv(content, "net.core.somaxconn"),
        lock_name="test-remove",
    )
    text = path.read_text()
    assert "net.core.somaxconn" not in text
    assert "other = 2" in text


def test_fstab_hugepage_idempotent(tmp_path):
    path = tmp_path / "fstab"
    path.write_text("UUID=x / ext4 defaults 0 1\n")
    for _ in range(3):
        file_edit.safe_update(
            str(path),
            lambda content: file_edit.upsert_fstab_hugepage(content, "1G", "/mnt/kap/huge_1G"),
            lock_name="test-fstab",
        )
    text = path.read_text()
    assert text.count("hugetlbfs pagesize=1G") == 1
    file_edit.safe_update(
        str(path), lambda content: file_edit.remove_fstab_hugepage(content, "1G"),
        lock_name="test-fstab",
    )
    assert "hugetlbfs pagesize=1G" not in path.read_text()


def test_grub_cmdline_update(tmp_path):
    path = tmp_path / "grub"
    path.write_text('GRUB_CMDLINE_LINUX="quiet hugepagesz=2M hugepages=4"\n')
    file_edit.safe_update(
        str(path),
        lambda content: file_edit.update_grub_cmdline(content, {"hugepagesz": "1G", "hugepages": 8}),
        lock_name="test-grub",
    )
    text = path.read_text()
    assert "hugepagesz=2M" not in text
    assert "hugepagesz=1G" in text
    assert "hugepages=8" in text
    file_edit.safe_update(
        str(path),
        lambda content: file_edit.update_grub_cmdline(content, {"hugepagesz": None, "hugepages": None}),
        lock_name="test-grub",
    )
    assert "hugepagesz=" not in path.read_text()
