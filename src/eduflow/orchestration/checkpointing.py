"""Own a durable LangGraph checkpoint connection for one application lifespan."""
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import aiosqlite
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from .schemas import GraphRequest, RoutingDecision, TaskSnapshot, WorkerResult


@asynccontextmanager
async def open_checkpointer(
    checkpoint_path: str | Path, *, business_path: str | Path,
) -> AsyncIterator[AsyncSqliteSaver]:
    checkpoint = Path(checkpoint_path).resolve()
    business = Path(business_path).resolve()
    if checkpoint == business or (
        checkpoint.exists() and business.exists() and checkpoint.samefile(business)
    ):
        raise ValueError("Use separate checkpoint and business databases")
    checkpoint.parent.mkdir(parents=True, exist_ok=True)
    state_types = (GraphRequest, RoutingDecision, TaskSnapshot, WorkerResult)
    serializer = JsonPlusSerializer(
        pickle_fallback=False,
        allowed_msgpack_modules=[(cls.__module__, cls.__name__) for cls in state_types],
    )
    async with aiosqlite.connect(str(checkpoint)) as connection:
        saver = AsyncSqliteSaver(connection, serde=serializer)
        await saver.setup()
        yield saver
