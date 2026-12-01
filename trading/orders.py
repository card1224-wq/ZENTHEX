"""Fail closed on unknown order results. No exchange API credentials are persisted."""
import asyncio
import json
import math
import os
import time
from pathlib import Path


def guard_path() -> Path:
    return Path(os.getenv("ZENTHEX_TRADING_STATE_DIR", "runtime-state")) / "live-position.json"


def recovery_required() -> bool:
    return guard_path().exists()


def save_guard(event: str, **details):
    path = guard_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as out:
        json.dump({"event": event, "updated_at": time.time(), **details}, out)
        out.flush()
        os.fsync(out.fileno())
    os.replace(temporary, path)


def clear_guard():
    guard_path().unlink(missing_ok=True)


async def read_order_with_retry(client, order_id, *, state=None, expect_list=False, attempts=3, pause=0.25):
    """Retry GET only; order submissions must never be retried automatically."""
    kwargs = {"state": state} if state else {}
    for attempt in range(attempts):
        try:
            result = await asyncio.wait_for(asyncio.to_thread(client.get_order, order_id, **kwargs), timeout=10)
        except (OSError, ValueError):
            result = None
        expected = list if expect_list else dict
        if isinstance(result, expected) and not (isinstance(result, dict) and result.get("error")):
            return result
        if isinstance(result, dict) and result.get("error"):
            break
        if attempt + 1 < attempts:
            await asyncio.sleep(pause)
    raise RuntimeError("주문 조회 응답을 확인하지 못했습니다. 신규 주문 없이 복구 기록을 유지합니다.")


def confirmed_fill(order):
    if order.get("state") not in {"done", "cancel"}:
        raise ValueError("주문이 아직 종결되지 않았습니다.")
    try:
        trades = order.get("trades") or []
        qty = sum(float(t["volume"]) for t in trades)
        funds = sum(float(t["funds"]) for t in trades)
        fee = float(order["paid_fee"])
        executed = float(order["executed_volume"])
        if (not all(math.isfinite(v) for v in (qty, funds, fee, executed))
                or any(not math.isfinite(float(t[k])) or float(t[k]) <= 0 for t in trades for k in ("volume", "funds"))
                or qty <= 0 or funds <= 0 or fee < 0
                or not math.isclose(qty, executed, rel_tol=1e-6, abs_tol=1e-12)):
            raise ValueError()
    except (KeyError, TypeError, ValueError, OverflowError) as error:
        raise RuntimeError("확정 체결량/대금/수수료가 불완전합니다. 거래소에서 확인하세요.") from error
    return {"quantity": qty, "funds": funds, "fee": fee, "state": order["state"]}


async def wait_for_fill(client, order_id: str, *, timeout: float = 20, poll: float = 0.5):
    if not order_id or not hasattr(client, "get_order"):
        raise RuntimeError("주문 확인용 ID/API가 없습니다. 거래소에서 주문을 확인하세요.")
    deadline = time.monotonic() + timeout
    while True:
        order = await read_order_with_retry(client, order_id)
        if order.get("state") in {"done", "cancel"}:
            return confirmed_fill(order)
        if time.monotonic() >= deadline:
            raise RuntimeError("체결 확인 시간 초과. 주문이 살아 있을 수 있어 자동 재주문하지 않습니다.")
        await asyncio.sleep(poll)
