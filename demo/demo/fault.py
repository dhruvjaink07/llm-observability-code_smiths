"""Inject a known fault on demand, so you know exactly when it starts and ends.

    uv run python demo/demo/fault.py slow_rag      one fault for two minutes (or: 1)
    uv run python demo/demo/fault.py all           all six, rotating every few seconds
    uv run python demo/demo/fault.py tour          all six, one after another
    uv run python demo/demo/fault.py healthy       normal traffic only
    uv run python demo/demo/fault.py off           clear a fault that was left on

A few seconds of healthy traffic come first, as a baseline. The fault starts
within five seconds and is always cleared at the end, also after Ctrl+C.
"""

import argparse
import asyncio
import random
import time
from typing import NamedTuple

import httpx
from traffic import BASE_URL, QUESTIONS

ROUTES = ("/ask", "/rag", "/agent")
BASELINE_SECONDS = 3.0
PAUSE_SECONDS = 0.3
DEFAULT_SECONDS = {"all": 120, "tour": 40, "healthy": 60}


class Fault(NamedTuple):
    symptom: str
    panel: str
    alert: str
    routes: tuple[str, ...] = ROUTES


# In the order of the team's issue list, so "1" to "6" work as names too.
FAULTS = {
    "slow_rag": Fault("retrieval takes 2.1 s", "Retrieval latency p50 / p95", "Slow RAG retrieval"),
    "poor_retrieval": Fault(
        "irrelevant context, HTTP 200", "Retrieval result", "Poor retrieval quality"
    ),
    "mcp_retry_loop": Fault(
        "3 MCP tool calls instead of 1",
        "Tool calls per agent request",
        "Runaway MCP retry loop",
        ("/agent",),
    ),
    "rate_limit": Fault("HTTP 429 on every request", "Responses by status code", "HTTP 429 burst"),
    "silent_bad": Fault("empty answer, HTTP 200", "Silent failures by type", "Empty answers"),
    "v2_regression": Fault(
        "prompt v2: slower, 3x tokens, generic answer",
        "Prompt version comparison",
        "Prompt v2 cost regression, Prompt v2 quality regression",
    ),
}

# Poor retrieval runs twice per rotation: its alert needs over 20% of retrievals.
ROTATION = [*FAULTS, "poor_retrieval"]


def log(message: str) -> None:
    print(f"{time.strftime('%H:%M:%S')}  {message}", flush=True)


async def set_fault(client: httpx.AsyncClient, name: str | None) -> None:
    response = await client.post("/admin/chaos", json={"profile": name})
    response.raise_for_status()


async def send(client: httpx.AsyncClient, route: str) -> str:
    """Send one question and describe what came back."""
    started = time.perf_counter()
    response = await client.post(route, json={"question": random.choice(QUESTIONS)})
    result = f"{route} {response.status_code} {time.perf_counter() - started:.1f}s"
    if response.status_code != 200:
        return result
    body = response.json()
    calls = f" mcp_calls={body['mcp_calls']}" if "mcp_calls" in body else ""
    answer = repr(body["answer"][:45])
    return f"{result} {body['prompt_version']} tokens={body['tokens']}{calls} {answer}"


async def send_round(client: httpx.AsyncClient, name: str | None) -> list[str]:
    """Set the fault, then send one request to each affected route.

    The fault is set every time because traffic.py clears it when it runs too.
    """
    await set_fault(client, name)
    routes = FAULTS[name].routes if name else ROUTES
    return await asyncio.gather(*(send(client, route) for route in routes))


async def hold(client: httpx.AsyncClient, name: str | None, seconds: float) -> None:
    """Keep one fault (or healthy traffic) going for a while."""
    if name:
        fault = FAULTS[name]
        log(f"FAULT ON   {name}: {fault.symptom}")
        log(f"           panel: {fault.panel} | alert: {fault.alert}")
    end = time.monotonic() + seconds
    first = True
    while first or time.monotonic() < end:
        results = await send_round(client, name)
        if first and name:
            for result in results:
                log(f"           {result}")
        first = False
        await asyncio.sleep(PAUSE_SECONDS)
    if name:
        log(f"FAULT OFF  {name}")


async def rotate(client: httpx.AsyncClient, seconds: float) -> None:
    """Cycle quickly through every fault, so all six are active at once."""
    log("ALL FAULTS ON, rotating")
    end = time.monotonic() + seconds
    first = True
    while first or time.monotonic() < end:
        for name in ROTATION if not first else FAULTS:
            results = await send_round(client, name)
            if first:
                log(f"           {name:15} {results[-1]}")
        first = False
    log("ALL FAULTS OFF")


async def run(target: str, seconds: float) -> None:
    async with httpx.AsyncClient(base_url=BASE_URL, timeout=30.0) as client:
        try:
            if target == "off":
                return
            log("healthy traffic")
            if target == "healthy":
                await hold(client, None, seconds)
                return
            await hold(client, None, BASELINE_SECONDS)
            if target == "all":
                await rotate(client, seconds)
            elif target == "tour":
                for name in FAULTS:
                    await hold(client, name, seconds)
                    await hold(client, None, BASELINE_SECONDS)
            else:
                await hold(client, target, seconds)
        finally:
            await set_fault(client, None)
            log("app is back to normal")


def main() -> None:
    names = list(FAULTS)
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "target",
        choices=[*names, *map(str, range(1, len(names) + 1)), "all", "tour", "healthy", "off"],
    )
    parser.add_argument(
        "--seconds", type=float, help="how long to run (for tour: how long per fault)"
    )
    args = parser.parse_args()

    target = names[int(args.target) - 1] if args.target.isdigit() else args.target
    seconds = args.seconds or DEFAULT_SECONDS.get(target, 120)
    try:
        asyncio.run(run(target, seconds))
    except KeyboardInterrupt:
        pass
    except httpx.ConnectError:
        raise SystemExit(f"No app at {BASE_URL}. Run: docker compose up --build -d") from None


if __name__ == "__main__":
    main()
