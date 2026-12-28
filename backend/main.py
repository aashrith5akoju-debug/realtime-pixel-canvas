import asyncio
import json
import os
import re
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import asyncpg
import redis.asyncio as aioredis
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.staticfiles import StaticFiles

GRID_SIZE = 100
COOLDOWN_SECONDS = 2
REDIS_CANVAS_KEY = "pixel_canvas"
REDIS_PUBSUB_CHANNEL = "pixel_updates"
REDIS_ONLINE_KEY = "online_users"
REDIS_URL = os.getenv("REDIS_URL", "redis://redis:6379")
DATABASE_URL = os.getenv(
    "DATABASE_URL", "postgresql://postgres:postgres@postgres:5432/pixelcanvas"
)
FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"
COLOR_PATTERN = re.compile(r"^#[0-9a-fA-F]{3,8}$|^[a-zA-Z]{1,32}$")


class ConnectionManager:
    """Tracks active WebSocket connections and broadcasts canvas updates."""

    def __init__(self) -> None:
        self.active_connections: list[WebSocket] = []

    async def connect(self, websocket: WebSocket) -> None:
        await websocket.accept()
        self.active_connections.append(websocket)

    def disconnect(self, websocket: WebSocket) -> None:
        if websocket in self.active_connections:
            self.active_connections.remove(websocket)

    async def broadcast(self, message: dict) -> None:
        for connection in list(self.active_connections):
            try:
                await connection.send_json(message)
            except Exception:
                # Ignore failed sends so one broken client does not block others
                pass


manager = ConnectionManager()
redis_client: aioredis.Redis | None = None
pg_pool: asyncpg.Pool | None = None


async def _publish_event(payload: dict) -> None:
    """Publish a JSON event to the shared Redis Pub/Sub channel."""
    assert redis_client is not None
    await redis_client.publish(REDIS_PUBSUB_CHANNEL, json.dumps(payload))


async def _warm_redis_from_db() -> dict[str, str]:
    """Load persisted pixels from PostgreSQL into Redis if Redis hash is empty."""
    assert redis_client is not None and pg_pool is not None
    if await redis_client.hlen(REDIS_CANVAS_KEY) > 0:
        return await redis_client.hgetall(REDIS_CANVAS_KEY)

    rows = await pg_pool.fetch("SELECT x, y, color FROM pixels")
    if not rows:
        return {}

    mapping = {f"{row['x']}:{row['y']}": row["color"] for row in rows}
    await redis_client.hset(REDIS_CANVAS_KEY, mapping=mapping)
    return mapping


async def _upsert_pixel(x: int, y: int, color: str) -> None:
    """Persist or update a pixel coordinate in PostgreSQL."""
    assert pg_pool is not None
    await pg_pool.execute(
        """
        INSERT INTO pixels (x, y, color, updated_at)
        VALUES ($1, $2, $3, NOW())
        ON CONFLICT (x, y)
        DO UPDATE SET color = EXCLUDED.color, updated_at = NOW()
        """,
        x,
        y,
        color,
    )


async def _redis_subscriber() -> None:
    """Subscribe to Redis Pub/Sub and broadcast incoming updates, reconnecting on transient drops."""
    while True:
        assert redis_client is not None
        pubsub = redis_client.pubsub()
        try:
            await pubsub.subscribe(REDIS_PUBSUB_CHANNEL)
            async for message in pubsub.listen():
                if message.get("type") != "message":
                    continue
                raw_data = message.get("data")
                if not isinstance(raw_data, str):
                    continue
                try:
                    data = json.loads(raw_data)
                except json.JSONDecodeError:
                    continue
                await manager.broadcast(data)
        except asyncio.CancelledError:
            raise
        except Exception:
            # Brief backoff before resubscribing if Redis restarts
            await asyncio.sleep(1)
        finally:
            try:
                await pubsub.unsubscribe(REDIS_PUBSUB_CHANNEL)
            except Exception:
                pass
            try:
                await pubsub.aclose()
            except Exception:
                pass


@asynccontextmanager
async def lifespan(app: FastAPI):
    global redis_client, pg_pool
    redis_client = aioredis.from_url(REDIS_URL, decode_responses=True)
    pg_pool = await asyncpg.create_pool(dsn=DATABASE_URL)

    await pg_pool.execute(
        """
        CREATE TABLE IF NOT EXISTS pixels (
            x INT,
            y INT,
            color TEXT NOT NULL,
            updated_at TIMESTAMPTZ DEFAULT NOW(),
            PRIMARY KEY (x, y)
        )
        """
    )
    await _warm_redis_from_db()

    subscriber_task = asyncio.create_task(_redis_subscriber())
    try:
        yield
    finally:
        subscriber_task.cancel()
        await asyncio.gather(subscriber_task, return_exceptions=True)
        if pg_pool is not None:
            await pg_pool.close()
        if redis_client is not None:
            await redis_client.aclose()


app = FastAPI(title="Collaborative Pixel Canvas", lifespan=lifespan)


@app.get("/health")
async def health_check() -> dict[str, str]:
    """Liveness endpoint for health checks."""
    return {"status": "ok"}


def _validate_pixel_payload(data: object) -> tuple[int, int, str] | None:
    """Validate incoming pixel placement payload and grid bounds."""
    if not isinstance(data, dict):
        return None

    x = data.get("x")
    y = data.get("y")
    color = data.get("color")

    if isinstance(x, bool) or isinstance(y, bool):
        return None
    if not isinstance(x, int) or not isinstance(y, int):
        return None
    if not (0 <= x < GRID_SIZE and 0 <= y < GRID_SIZE):
        return None
    if not isinstance(color, str) or not COLOR_PATTERN.match(color.strip()):
        return None

    return x, y, color.strip()


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket) -> None:
    await manager.connect(websocket)
    client_id = uuid.uuid4().hex
    presence_tracked = False

    try:
        assert redis_client is not None
        pixels = await _warm_redis_from_db()
        await websocket.send_json({"type": "init", "pixels": pixels})

        online_count = await redis_client.incr(REDIS_ONLINE_KEY)
        presence_tracked = True
        await _publish_event({"type": "presence", "count": online_count})

        while True:
            raw_message = await websocket.receive_text()
            try:
                payload = json.loads(raw_message)
            except json.JSONDecodeError:
                await websocket.send_json(
                    {"type": "error", "message": "Invalid JSON payload."}
                )
                continue

            parsed = _validate_pixel_payload(payload)
            if parsed is None:
                await websocket.send_json(
                    {
                        "type": "error",
                        "message": f"Invalid pixel coordinates (0-{GRID_SIZE - 1}) or color.",
                    }
                )
                continue

            x, y, color = parsed
            cooldown_key = f"cooldown:{client_id}"
            allowed = await redis_client.set(
                cooldown_key, "1", ex=COOLDOWN_SECONDS, nx=True
            )
            if not allowed:
                ttl = await redis_client.ttl(cooldown_key)
                wait_hint = f"{ttl}s" if isinstance(ttl, int) and ttl > 0 else "a moment"
                await websocket.send_json(
                    {
                        "type": "error",
                        "message": f"Cooldown active! Wait {wait_hint} before placing another pixel.",
                    }
                )
                continue

            await redis_client.hset(REDIS_CANVAS_KEY, f"{x}:{y}", color)
            await _publish_event({"type": "update", "x": x, "y": y, "color": color})
            await _upsert_pixel(x, y, color)
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        manager.disconnect(websocket)
        if presence_tracked and redis_client is not None:
            try:
                online_count = await redis_client.decr(REDIS_ONLINE_KEY)
                if online_count < 0:
                    await redis_client.set(REDIS_ONLINE_KEY, 0)
                    online_count = 0
                await _publish_event({"type": "presence", "count": online_count})
            except Exception:
                pass


if FRONTEND_DIR.is_dir():
    app.mount("/", StaticFiles(directory=FRONTEND_DIR, html=True), name="frontend")
