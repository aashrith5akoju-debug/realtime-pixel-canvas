<div align="center">

![Real-Time Collaborative Pixel Canvas](./assets/banner.svg)

<br />

![Python](https://img.shields.io/badge/Python-3.11-3776AB?style=for-the-badge&logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-Async%20WS-0EA5E9?style=for-the-badge&logo=fastapi&logoColor=white)
![Redis](https://img.shields.io/badge/Redis-Hash%20%26%20Pub%2FSub-F43F5E?style=for-the-badge&logo=redis&logoColor=white)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-16--alpine-10B981?style=for-the-badge&logo=postgresql&logoColor=white)
![Nginx](https://img.shields.io/badge/Nginx-Edge%20Proxy-009639?style=for-the-badge&logo=nginx&logoColor=white)
![Docker](https://img.shields.io/badge/Docker-Compose-2496ED?style=for-the-badge&logo=docker&logoColor=white)

<p><strong>A multiplayer 100×100 collaborative pixel canvas inspired by r/place, engineered with WebSockets, atomic Redis rate limiting, Pub/Sub fanout, and durable PostgreSQL persistence.</strong></p>

</div>

---

## ✨ Highlights

- **100×100 Live Canvas (`frontend/index.html`)** — Zero-framework HTML5 Canvas client with an offscreen pixel buffer (`imageSmoothingEnabled = false`), scroll-to-zoom (`1.0x`–`6.0x`), drag-to-pan, 8-color palette, live `(x, y)` coordinate readout, and online presence indicator.
- **Resilient Real-Time Transport (`nginx.conf` + `backend/main.py`)** — Full-duplex WebSockets proxied through Nginx (`proxy_read_timeout 86400`) with automatic exponential backoff reconnection (`1s` → `10s`) on the client and a self-healing Redis subscriber task on the server.
- **Atomic Cooldown Enforcement** — Per-connection rate limiting (`2s` cooldown) using Redis `SET cooldown:{client_id} 1 EX 2 NX` to prevent burst abuse without lock contention.
- **Multi-Instance Fanout Ready** — Decoupled Redis Pub/Sub (`pixel_updates`) broadcasts both `update` and `presence` events to every connected FastAPI worker.
- **Crash-Safe Persistence & Cold-Start Hydration** — Every pixel mutation is upserted into PostgreSQL (`pixels` table) and automatically re-warmed into the Redis `pixel_canvas` hash if Redis starts empty.

---

## 🏗️ 3D Layered System Architecture

```mermaid
flowchart TB
    subgraph L1["Layer 1: Edge & Client Plane"]
        direction LR
        C1["Browser Clients (HTML5 Canvas SPA)"]
        NGX["Nginx Reverse Proxy (Port 80)"]
        C1 -- "HTTP Static Assets (/)" --> NGX
        C1 <-- "WebSocket Upgrade (/ws)" --> NGX
    end

    subgraph L2["Layer 2: Async Compute Plane (FastAPI / Uvicorn :8000)"]
        direction LR
        WS["WS Endpoint (/ws)"]
        HP["Health Check (GET /health)"]
        CM["ConnectionManager (In-Memory Sockets)"]
        SUB["Redis Subscriber Task (_redis_subscriber)"]
        VAL["Payload Validator (0..99 bounds & color regex)"]
        WS --> VAL
        SUB --> CM
    end

    subgraph L3["Layer 3: Hot State & Pub/Sub Plane (Redis :6379)"]
        direction LR
        HASH["Hash: pixel_canvas (x:y -> color)"]
        RL["TTL Key: cooldown:{client_id} (SET EX 2 NX)"]
        PRES["Counter: online_users (INCR / DECR)"]
        BUS["Pub/Sub Channel: pixel_updates"]
    end

    subgraph L4["Layer 4: Durable Persistence Plane (PostgreSQL 16 :5432)"]
        direction LR
        PG["Table: pixels (x, y, color, updated_at)"]
        VOL["Docker Volume: postgres_data"]
        PG --- VOL
    end

    NGX <-- "proxy_pass http://backend:8000/ws" --> WS
    VAL -- "1. Atomic Cooldown Check" --> RL
    WS -- "2. HSET & HGETALL" --> HASH
    WS -- "3. INCR / DECR" --> PRES
    WS -- "4. PUBLISH update / presence" --> BUS
    BUS -- "5. Fanout JSON Events" --> SUB
    WS -- "6. UPSERT ON CONFLICT (x, y)" --> PG
    PG -. "Cold-Start Hydration (_warm_redis_from_db)" .-> HASH
    CM -. "Broadcast JSON Frames" .-> NGX

    style L1 fill:#0f172a,stroke:#38bdf8,stroke-width:2px,color:#e2e8f0
    style L2 fill:#130d24,stroke:#a78bfa,stroke-width:2px,color:#e2e8f0
    style L3 fill:#1f111c,stroke:#f43f5e,stroke-width:2px,color:#e2e8f0
    style L4 fill:#071f1a,stroke:#10b981,stroke-width:2px,color:#e2e8f0

    classDef client fill:#0c4a6e,stroke:#38bdf8,stroke-width:1.5px,color:#f8fafc
    classDef compute fill:#2e1065,stroke:#a78bfa,stroke-width:1.5px,color:#f8fafc
    classDef redis fill:#4c0519,stroke:#f43f5e,stroke-width:1.5px,color:#f8fafc
    classDef db fill:#064e3b,stroke:#10b981,stroke-width:1.5px,color:#f8fafc

    class C1,NGX client
    class WS,HP,CM,SUB,VAL compute
    class HASH,RL,PRES,BUS redis
    class PG,VOL db
```

---

## ⚡ Real-Time Pixel Placement Lifecycle

```mermaid
sequenceDiagram
    autonumber
    participant Client as Browser Client
    participant Nginx as Nginx Proxy (:80)
    participant API as FastAPI /ws (:8000)
    participant Redis as Redis (:6379)
    participant PG as PostgreSQL (:5432)
    participant Peers as All Connected Clients

    Client->>Nginx: Click cell (x, y) -> WS send {x, y, color}
    Nginx->>API: Forward frame over upgraded WebSocket
    API->>API: _validate_pixel_payload (0 <= x,y < 100, color regex)

    alt Invalid JSON / coordinates / color
        API-->>Client: {type: "error", message: "Invalid ..."}
    else Valid Payload
        API->>Redis: SET cooldown:{client_id} "1" EX 2 NX
        alt Cooldown Active (key exists)
            API->>Redis: TTL cooldown:{client_id}
            API-->>Client: {type: "error", message: "Cooldown active! Wait Xs..."}
        else Allowed (key acquired)
            API->>Redis: HSET pixel_canvas "x:y" color
            API->>Redis: PUBLISH pixel_updates {type: "update", x, y, color}
            par Durable Write
                API->>PG: INSERT INTO pixels ... ON CONFLICT (x, y) DO UPDATE
            and Pub/Sub Fanout
                Redis-->>API: Deliver message to _redis_subscriber
                API-->>Peers: ConnectionManager.broadcast({type: "update", x, y, color})
            end
        end
    end
```

### WebSocket Message Protocol (`/ws`)

| Direction | `type` | Payload Shape | Description |
| :--- | :--- | :--- | :--- |
| Client → Server | — | `{"x": 42, "y": 17, "color": "#3b82f6"}` | Request to paint a pixel at `(x, y)` |
| Server → Client | `init` | `{"type": "init", "pixels": {"42:17": "#3b82f6", ...}}` | Full canvas snapshot sent immediately on connect |
| Server → Client | `update` | `{"type": "update", "x": 42, "y": 17, "color": "#3b82f6"}` | Broadcast when any client paints a pixel |
| Server → Client | `presence` | `{"type": "presence", "count": 5}` | Broadcast when `online_users` increments/decrements |
| Server → Client | `error` | `{"type": "error", "message": "..."}` | Sent to sender on invalid payload or active 2s cooldown |

---

## 🧩 Architectural Breakdown

| Layer | Technology | Repository File(s) | Key Responsibilities & Data Structures |
| :--- | :--- | :--- | :--- |
| **Presentation** | HTML5 Canvas, Vanilla CSS/JS | `frontend/index.html` | `100×100` grid rendered via offscreen `bufferCanvas` (`1000×1000` world); zoom (`1.0x`–`6.0x`), pan (`4px` drag threshold), 8-color palette, live coordinates, presence pill, exponential backoff WS reconnect (`1s`–`10s`) |
| **Edge Gateway** | Nginx (`nginx:alpine`) | `nginx.conf`, `docker-compose.yml` | Listens on port `80`; serves static assets with SPA fallback (`try_files`); upgrades `/ws` to `http://backend:8000/ws` (`HTTP/1.1`, `Upgrade`/`Connection` headers, `X-Real-IP`, `X-Forwarded-For`, `proxy_read_timeout 86400`) |
| **Application** | Python 3.11, FastAPI, Uvicorn, `asyncpg`, `redis.asyncio` | `backend/main.py`, `backend/Dockerfile`, `backend/requirements.txt` | `GET /health` liveness probe and `WS /ws` handler; `ConnectionManager` socket pool; `lifespan` startup DB migration & cache warming; `_redis_subscriber` background task with 1s retry loop; payload validation (`COLOR_PATTERN`, `GRID_SIZE = 100`) |
| **Hot Cache & Bus** | Redis (`redis:alpine`) | `backend/main.py`, `docker-compose.yml` | Hash `pixel_canvas` (`"x:y"` → color), Pub/Sub channel `pixel_updates`, counter `online_users` (`INCR`/`DECR` clamped `>= 0`), TTL key `cooldown:{client_id}` (`SET ... EX 2 NX`, per-connection UUIDv4) |
| **Persistence** | PostgreSQL 16 (`postgres:16-alpine`) | `backend/main.py`, `docker-compose.yml` | Database `pixelcanvas` on volume `postgres_data`; table `pixels (x INT, y INT, color TEXT NOT NULL, updated_at TIMESTAMPTZ DEFAULT NOW(), PRIMARY KEY (x, y))`; idempotent upsert and cold-start Redis hydration |

---

## 📁 Repository Structure

```text
realtime-pixel-canvas/
├── assets/
│   └── banner.svg             # 3D isometric voxel hero banner
├── backend/
│   ├── Dockerfile             # python:3.11-slim image running uvicorn main:app
│   ├── main.py                # FastAPI app, WS endpoint, Redis Pub/Sub & PostgreSQL sync
│   └── requirements.txt       # fastapi, uvicorn[standard], redis, asyncpg
├── frontend/
│   └── index.html             # Self-contained 100x100 Canvas UI with zoom, pan & presence
├── .gitignore                 # Excludes venv/, caches, .env, and OS metadata
├── docker-compose.yml         # Orchestrates redis, postgres, backend, and nginx services
├── nginx.conf                 # Static hosting + WebSocket reverse proxy configuration
└── README.md                  # Architecture diagrams, protocol docs, and setup guide
```

---

## 🚀 Local Quick Start

### Prerequisites
- [Docker](https://docs.docker.com/get-docker/) and Docker Compose v2+

### Run the Full Stack

```bash
git clone https://github.com/aashrith5akoju-debug/realtime-pixel-canvas.git
cd realtime-pixel-canvas
docker compose up --build
```

Docker Compose waits for `redis` (`redis-cli ping`) and `postgres` (`pg_isready -U postgres -d pixelcanvas`) healthchecks to pass before starting `backend` and `nginx`.

- **Application UI:** `http://localhost`
- **WebSocket Endpoint:** `ws://localhost/ws`
- **Stop Services (preserve canvas data):** `docker compose down`
- **Stop Services & Wipe Database Volume:** `docker compose down -v`

> **Note:** FastAPI exposes `GET /health` on container port `8000` inside the Compose network (`{"status": "ok"}`). To reach `/health` from the host, add a `location /health` proxy block in `nginx.conf` or publish port `8000:8000` on the `backend` service.

---

## ☁️ Production Deployment (Render)

You can deploy the stack on [Render](https://render.com/) using managed data services plus a Web Service and Static Site:

1. **PostgreSQL (Render Postgres)**
   - Create a managed PostgreSQL instance and copy its **Internal Database URL** for `DATABASE_URL`.
   - The `pixels` table is automatically created on backend startup via FastAPI's `lifespan` hook.

2. **Redis (Render Key Value)**
   - Create a managed Redis-compatible Key Value instance and note its internal connection URL (`REDIS_URL`).
   - *Important:* `backend/main.py` currently connects with `aioredis.Redis(host="redis", port=6379, decode_responses=True)`. Before deploying to Render's managed Key Value service, update `lifespan()` to read `REDIS_URL` from the environment (e.g., `aioredis.from_url(os.getenv("REDIS_URL", "redis://redis:6379"), decode_responses=True)`).

3. **Backend API (Render Web Service — Docker)**
   - Root Directory: `backend` (uses `backend/Dockerfile`)
   - Environment Variables:
     - `DATABASE_URL` → Internal Database URL from Step 1
     - `REDIS_URL` → Internal Redis URL from Step 2 (after updating `lifespan()`)
   - Health Check Path: `/health`
   - Ensure the start command binds to Render's `$PORT` (or set `PORT=8000`).

4. **Frontend (Render Static Site)**
   - Publish Directory: `frontend`
   - Add a **Rewrite / Route** rule so `/ws` proxies to your backend Web Service URL, or update `wsUrl` in `frontend/index.html` to point directly to `wss://<your-backend-service>.onrender.com/ws`.

---

## 🗄️ Configuration Reference

| Variable / Constant | Location | Default | Purpose |
| :--- | :--- | :--- | :--- |
| `DATABASE_URL` | `backend/main.py` / `docker-compose.yml` | `postgresql://postgres:postgres@postgres:5432/pixelcanvas` | PostgreSQL DSN for `asyncpg` connection pool |
| `GRID_SIZE` | `backend/main.py` & `frontend/index.html` | `100` | Width and height of the square canvas (`10,000` pixels) |
| `COOLDOWN_SECONDS` | `backend/main.py` | `2` | Per-connection rate limit window enforced via Redis `SET EX NX` |
| `REDIS_CANVAS_KEY` | `backend/main.py` | `pixel_canvas` | Redis Hash storing full canvas state |
| `REDIS_PUBSUB_CHANNEL` | `backend/main.py` | `pixel_updates` | Redis Pub/Sub channel for `update` and `presence` events |
| `REDIS_ONLINE_KEY` | `backend/main.py` | `online_users` | Redis counter tracking active WebSocket connections |
