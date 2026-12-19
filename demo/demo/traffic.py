
"""Generate synthetic customer-support traffic for the observability demo."""

import argparse
import asyncio
import random
import uuid

import httpx

BASE_URL = "http://127.0.0.1:8000"

QUESTIONS = [
    "Can I get a refund for my recent purchase?",
    "How long does a billing issue take to resolve?",
    "What is included in the Pro pricing plan?",
    "I need help escalating my support ticket.",
    "Why was I charged twice this month?",
    "Can you explain your refund policy?",
]

# Customers do paste personal data into chat. These prove it is masked before it
# reaches Tempo or Loki.
PII_SUFFIX = " You can reach me at {email} or {phone}, my PAN is {pan}."
PII_QUESTION_RATE = 0.1

CHAOS_PROFILES = [
    "slow_rag",
    "poor_retrieval",
    "rate_limit",
    "mcp_retry_loop",
    "silent_bad",
    "v2_regression",
]

FAKE_CUSTOMERS = [
    {
        "email": "alex.sharma@example.com",
        "phone": "+91-9876543210",
        "pan": "ABCDE1234F",
    },
    {
        "email": "riya.patel@example.com",
        "phone": "+91-9123456780",
        "pan": "FGHIJ5678K",
    },
    {
        "email": "sam.wilson@example.com",
        "phone": "+1-202-555-0147",
        "pan": "KLMNO9012P",
    },
]


async def send_request(
    client: httpx.AsyncClient,
    endpoint: str,
    chaos_profile: str | None = None,
) -> None:
    customer = random.choice(FAKE_CUSTOMERS)

    question = random.choice(QUESTIONS)
    if random.random() < PII_QUESTION_RATE:
        question += PII_SUFFIX.format(**customer)

    payload = {
        "question": question,
        "user_id": f"user-{uuid.uuid4().hex[:8]}",
        "session_id": f"session-{uuid.uuid4().hex[:8]}",
        "email": customer["email"],
        "phone": customer["phone"],
        "pan": customer["pan"],
        "prompt_version": "v2" if chaos_profile == "v2_regression" else "v1",
    }

    headers: dict[str, str] = {}
    if chaos_profile:
        headers["X-Chaos-Profile"] = chaos_profile

    try:
        response = await client.post(endpoint, json=payload, headers=headers)
        print(
            f"{endpoint:8} | "
            f"chaos={chaos_profile or 'none':16} | "
            f"status={response.status_code}"
        )

    except httpx.HTTPError as exc:
        print(f"{endpoint} | request failed: {exc}")


async def wait_for_app(
    client: httpx.AsyncClient,
    timeout: float = 30.0,
    poll_interval: float = 0.5,
) -> None:
    """Wait until the demo API responds 200 on /health."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    announced = False

    while True:
        try:
            response = await client.get("/health")
            if response.status_code == 200:
                if announced:
                    print(f"Service is ready at {client.base_url}.")
                return
        except httpx.HTTPError:
            pass

        if loop.time() >= deadline:
            raise RuntimeError(
                f"Timed out after {timeout:.0f}s waiting for {client.base_url}/health. "
                "Check `docker compose logs demo-app`."
            )

        if not announced:
            print(f"Waiting for {client.base_url}/health ...")
            announced = True
        await asyncio.sleep(poll_interval)


async def run_traffic(total_requests: int, interval: float) -> None:
    endpoints = ["/ask", "/rag", "/agent"]

    async with httpx.AsyncClient(
        base_url=BASE_URL,
        timeout=30.0,
    ) as client:
        await wait_for_app(client)
        # Reset any previously active global chaos profile.
        await client.post("/admin/chaos", json={"profile": None})

        for index in range(total_requests):
            # 95% normal traffic, 5% chaos traffic.
            chaos_profile = (
                random.choice(CHAOS_PROFILES)
                if random.random() < 0.05
                else None
            )

            if chaos_profile == "mcp_retry_loop":
                endpoint = "/agent"
            elif chaos_profile in {"slow_rag", "poor_retrieval"}:
                endpoint = "/rag"
            elif chaos_profile in {"rate_limit", "v2_regression"}:
                endpoint = "/ask"
            elif chaos_profile == "silent_bad":
                endpoint = random.choice(endpoints)
            else:
                endpoint = random.choice(endpoints)

            await send_request(client, endpoint, chaos_profile)

            await asyncio.sleep(interval)

    print(f"\nFinished generating {total_requests} requests.")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Generate synthetic customer-support traffic."
    )
    parser.add_argument("--requests", type=int, default=100)
    parser.add_argument("--interval", type=float, default=0.2)
    args = parser.parse_args()

    asyncio.run(run_traffic(args.requests, args.interval))


if __name__ == "__main__":
    main()
