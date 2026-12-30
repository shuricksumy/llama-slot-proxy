import os
import sys
import asyncio
import json
import logging
import time
import yaml
from aiohttp import web, ClientSession, ClientTimeout

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO"),
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("llama-slot-proxy")

CONFIG_PATH = os.environ.get("CONFIG_PATH", "/config/config.yaml")
DEFAULT_UPSTREAM_TIMEOUT = 1800
DEFAULT_YIELD_LINGER = 20
DEFAULT_YIELD_MAX_WAIT = 60
YIELD_POLL = 0.25


def is_valid_timeout(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0


def load_config(path):
    if not os.path.isfile(path):
        log.error(f"Config file not found at {path}")
        sys.exit(1)
    with open(path, "r") as f:
        cfg = yaml.safe_load(f) or {}

    if "llama_url" not in cfg:
        log.error("Config missing required top-level key: llama_url")
        sys.exit(1)
    if not isinstance(cfg["llama_url"], str):
        log.error("Config key llama_url must be a string")
        sys.exit(1)
    if "agents" not in cfg or not isinstance(cfg["agents"], dict) or not cfg["agents"]:
        log.error("Config missing required top-level key: agents (must be a non-empty mapping)")
        sys.exit(1)

    # UPSTREAM_TIMEOUT env var overrides the config file value
    env_timeout = os.environ.get("UPSTREAM_TIMEOUT")
    if env_timeout:
        try:
            cfg["upstream_timeout"] = float(env_timeout)
        except ValueError:
            log.error(f"UPSTREAM_TIMEOUT env var must be a number, got '{env_timeout}'")
            sys.exit(1)
    cfg.setdefault("upstream_timeout", DEFAULT_UPSTREAM_TIMEOUT)
    if not is_valid_timeout(cfg["upstream_timeout"]):
        log.error("Config key upstream_timeout must be a positive number (seconds)")
        sys.exit(1)

    for name, agent_cfg in cfg["agents"].items():
        if "id_slot" not in agent_cfg:
            log.error(f"Agent '{name}' is missing required field: id_slot")
            sys.exit(1)
        if "llama_url" in agent_cfg and not isinstance(agent_cfg["llama_url"], str):
            log.error(f"Agent '{name}' llama_url must be a string if provided")
            sys.exit(1)
        if "upstream_timeout" in agent_cfg and not is_valid_timeout(agent_cfg["upstream_timeout"]):
            log.error(f"Agent '{name}' upstream_timeout must be a positive number (seconds) if provided")
            sys.exit(1)
        if "yield_to" in agent_cfg:
            others = agent_cfg["yield_to"]
            if (
                not isinstance(others, list)
                or not others
                or any(not isinstance(o, str) or o == name or o not in cfg["agents"] for o in others)
            ):
                log.error(f"Agent '{name}' yield_to must be a list of other agents' names")
                sys.exit(1)
        for key in ("yield_linger", "yield_max_wait"):
            if key in agent_cfg and agent_cfg[key] != 0 and not is_valid_timeout(agent_cfg[key]):
                log.error(f"Agent '{name}' {key} must be a number of seconds, 0 or more")
                sys.exit(1)

    return cfg


CONFIG = load_config(CONFIG_PATH)
LLAMA_URL = CONFIG["llama_url"].rstrip("/")
AGENTS = CONFIG["agents"]
UPSTREAM_TIMEOUT = CONFIG["upstream_timeout"]
LISTEN_HOST = CONFIG.get("listen_host", "0.0.0.0")
LISTEN_PORT = int(CONFIG.get("listen_port", 8090))

log.info(f"Loaded config from {CONFIG_PATH}")
log.info(f"Forwarding to llama.cpp at {LLAMA_URL}")
log.info(f"Upstream timeout: {UPSTREAM_TIMEOUT:g}s")
for name, agent_cfg in AGENTS.items():
    agent_url = agent_cfg.get("llama_url", LLAMA_URL)
    agent_timeout = agent_cfg.get("upstream_timeout", UPSTREAM_TIMEOUT)
    log.info(
        f"  agent '{name}' -> id_slot {agent_cfg['id_slot']}, upstream {agent_url}, "
        f"timeout {agent_timeout:g}s"
        + (f", yields to {', '.join(agent_cfg['yield_to'])}" if "yield_to" in agent_cfg else "")
    )

# For yield_to: requests now at llama-server, and when the last one ended, per agent
RUNNING = {}
LAST_END = {}


def is_active(agent, linger):
    """True while an agent has a request running, or had one in the last `linger` seconds."""
    if RUNNING.get(agent):
        return True
    return agent in LAST_END and time.monotonic() - LAST_END[agent] < linger


async def wait_for_turn(request, agent, agent_cfg):
    """Hold a request while the agents in its yield_to are active, for yield_max_wait at most.

    Returns False if the caller hung up meanwhile. A request that llama-server is already
    working on is never interrupted."""
    others = agent_cfg.get("yield_to", [])
    linger = agent_cfg.get("yield_linger", DEFAULT_YIELD_LINGER)
    max_wait = agent_cfg.get("yield_max_wait", DEFAULT_YIELD_MAX_WAIT)
    start = time.monotonic()
    held = False
    while any(is_active(o, linger) for o in others):
        waited = time.monotonic() - start
        if waited >= max_wait:
            log.info(f"'{agent}' goes ahead after the maximum wait of {max_wait:g}s")
            return True
        if request.transport is None or request.transport.is_closing():
            log.info(f"'{agent}' caller hung up after waiting {waited:.1f}s, request dropped")
            return False
        held = True
        await asyncio.sleep(min(YIELD_POLL, max_wait - waited))
    if held:
        log.info(f"'{agent}' waited {time.monotonic() - start:.1f}s for its turn")
    return True


async def health(request):
    return web.json_response({"status": "ok", "agents": list(AGENTS.keys())})


async def reload_config(request):
    """POST /_reload - re-read the config file without restarting the container."""
    global CONFIG, LLAMA_URL, AGENTS, UPSTREAM_TIMEOUT
    try:
        CONFIG = load_config(CONFIG_PATH)
    except SystemExit:
        return web.json_response({"error": "failed to reload config, check logs"}, status=500)
    LLAMA_URL = CONFIG["llama_url"].rstrip("/")
    AGENTS = CONFIG["agents"]
    UPSTREAM_TIMEOUT = CONFIG["upstream_timeout"]
    log.info(f"Config reloaded (upstream timeout {UPSTREAM_TIMEOUT:g}s)")
    return web.json_response({"status": "reloaded", "agents": list(AGENTS.keys())})


async def proxy(request):
    agent = request.match_info["agent"]
    agent_cfg = AGENTS.get(agent)
    if agent_cfg is None:
        return web.json_response(
            {"error": f"unknown agent '{agent}'", "known_agents": list(AGENTS.keys())},
            status=404,
        )

    raw_body = await request.read()
    try:
        payload = json.loads(raw_body) if raw_body else {}
    except json.JSONDecodeError:
        return web.json_response({"error": "request body is not valid JSON"}, status=400)

    # The actual fix: force this agent onto its own configured slot every time
    payload["id_slot"] = agent_cfg["id_slot"]

    # Allow optional per-agent overrides (e.g. force cache_prompt on)
    for key, value in agent_cfg.get("extra_params", {}).items():
        payload.setdefault(key, value)

    tail = request.match_info["tail"] or "/"
    base_url = agent_cfg.get("llama_url", LLAMA_URL).rstrip("/")
    target_url = f"{base_url}{tail}"
    timeout = agent_cfg.get("upstream_timeout", UPSTREAM_TIMEOUT)

    forward_headers = {
        k: v for k, v in request.headers.items()
        if k.lower() not in ("host", "content-length")
    }

    if not await wait_for_turn(request, agent, agent_cfg):
        return web.json_response({"error": "caller hung up while waiting"}, status=499)

    RUNNING[agent] = RUNNING.get(agent, 0) + 1
    try:
        async with ClientSession(timeout=ClientTimeout(total=timeout, sock_read=timeout)) as session:
            async with session.request(
                request.method,
                target_url,
                json=payload,
                headers=forward_headers,
            ) as resp:
                data = await resp.read()
                return web.Response(
                    body=data,
                    status=resp.status,
                    content_type=resp.content_type,
                )
    except Exception as e:
        log.error(f"Error proxying request for agent '{agent}': {type(e).__name__}: {e}")
        status = 504 if isinstance(e, asyncio.TimeoutError) else 502
        return web.json_response(
            {"error": "upstream request failed", "detail": f"{type(e).__name__}: {e}"},
            status=status,
        )
    finally:
        RUNNING[agent] -= 1
        LAST_END[agent] = time.monotonic()


app = web.Application()
app.router.add_get("/_health", health)
app.router.add_post("/_reload", reload_config)
app.router.add_route("*", "/{agent}{tail:/.*}", proxy)

if __name__ == "__main__":
    web.run_app(app, host=LISTEN_HOST, port=LISTEN_PORT)
