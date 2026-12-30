"""飞书这一侧直接从进程环境读的设置：共享密钥文件服务不了，manage_secret 不写，建共享组也不抄。

平台描述声明的实例身份不在这里列：身份先判，列了也不生效。
"""
from __future__ import annotations

ENTRY_NODE_ENV = "FEISHU_ENTRY_NODE_ID"

# 适配进程启动时读一次。
STARTUP_ENV: frozenset[str] = frozenset({ENTRY_NODE_ENV})


def process_env_names() -> frozenset[str]:
    return STARTUP_ENV
