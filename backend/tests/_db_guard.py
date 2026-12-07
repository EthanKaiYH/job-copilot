"""远端数据库护栏：测试只允许指向本机回环地址。

独立成纯函数模块（不依赖 app.*），conftest 与 MySQL 集成测试都可复用。
"""

from __future__ import annotations

LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def assert_local_db(host: str, *, allow_remote: bool = False) -> None:
    """host 非回环且未显式放行时抛 RuntimeError。

    消息故意不包含传入的主机名真实值：护栏报错常被截图/贴进日志，
    不能因此泄露线上数据库地址。
    """
    if allow_remote or host in LOOPBACK_HOSTS:
        return
    raise RuntimeError(
        "拒绝在非本机数据库上运行测试；当前配置的主机不是本机。"
        "如确需放行，设置环境变量 ALLOW_REMOTE_DB_TESTS=1（不推荐）。"
    )
