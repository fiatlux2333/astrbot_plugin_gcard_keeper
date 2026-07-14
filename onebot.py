from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Protocol


class OneBotClient(Protocol):
    async def get_group_list(self) -> list[dict[str, Any]]: ...

    async def get_group_member_info(
        self, group_id: int, user_id: int, no_cache: bool = False
    ) -> dict[str, Any]: ...

    async def get_group_member_list(
        self, group_id: int, no_cache: bool = False
    ) -> list[dict[str, Any]]: ...

    async def set_group_card(self, group_id: int, user_id: int, card: str) -> None: ...

    async def send_group_message(self, group_id: int, text: str) -> None: ...

    async def send_private_message(self, user_id: int, text: str) -> None: ...


class AiocqhttpOneBotClient:
    def __init__(self, api: Any, self_id: int | None) -> None:
        self.api = api
        self.self_id = self_id

    def _routing_params(self) -> dict[str, int]:
        return {} if self.self_id is None else {"self_id": self.self_id}

    async def _call_action(self, action: str, **params: Any) -> Any:
        return await self.api.call_action(action, **params, **self._routing_params())

    async def get_login_info(self) -> dict[str, Any]:
        result = await self._call_action("get_login_info")
        return dict(result) if isinstance(result, dict) else {}

    async def get_group_list(self) -> list[dict[str, Any]]:
        result = await self._call_action("get_group_list")
        return list(result) if isinstance(result, Sequence) else []

    async def get_group_member_info(
        self, group_id: int, user_id: int, no_cache: bool = False
    ) -> dict[str, Any]:
        result = await self._call_action(
            "get_group_member_info",
            group_id=group_id,
            user_id=user_id,
            no_cache=no_cache,
        )
        return dict(result) if isinstance(result, dict) else {}

    async def get_group_member_list(
        self, group_id: int, no_cache: bool = False
    ) -> list[dict[str, Any]]:
        result = await self._call_action(
            "get_group_member_list",
            group_id=group_id,
            no_cache=no_cache,
        )
        return list(result) if isinstance(result, Sequence) else []

    async def set_group_card(self, group_id: int, user_id: int, card: str) -> None:
        await self._call_action(
            "set_group_card", group_id=group_id, user_id=user_id, card=card
        )

    async def send_group_message(self, group_id: int, text: str) -> None:
        await self._call_action(
            "send_group_msg",
            group_id=group_id,
            message=[{"type": "text", "data": {"text": text}}],
        )

    async def send_private_message(self, user_id: int, text: str) -> None:
        await self._call_action(
            "send_private_msg",
            user_id=user_id,
            message=[{"type": "text", "data": {"text": text}}],
        )
