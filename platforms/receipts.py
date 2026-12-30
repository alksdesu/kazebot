"""发送回执里的去向摘要：适配器报回执、核心层认「是不是发回给发起人」，算的得是同一个值。"""
from __future__ import annotations

import hashlib
from typing import Any

DESTINATION_PRIVATE = "private"
DESTINATION_GROUP = "group"
DESTINATIONS = (DESTINATION_PRIVATE, DESTINATION_GROUP)


def destination_scope(platform_id: str, destination: str, target: Any) -> str:
    return hashlib.sha256(f"{platform_id}:{destination}:{target}".encode()).hexdigest()
