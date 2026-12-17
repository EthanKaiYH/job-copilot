"""远端库护栏 assert_local_db 的单元测试。"""

from __future__ import annotations

import pytest

from _db_guard import LOOPBACK_HOSTS, assert_local_db


def test_loopback_hosts_pass():
    for host in LOOPBACK_HOSTS:
        # 不抛即通过
        assert_local_db(host)


def test_remote_host_rejected():
    with pytest.raises(RuntimeError):
        assert_local_db("203.0.113.10")


def test_allow_remote_flag_bypasses():
    # 不抛即通过
    assert_local_db("203.0.113.10", allow_remote=True)


def test_message_hides_real_host():
    # 报错信息不能携带真实主机名，避免截图/日志泄露线上地址
    with pytest.raises(RuntimeError) as excinfo:
        assert_local_db("203.0.113.10")
    assert "203.0.113.10" not in str(excinfo.value)
