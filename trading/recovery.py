"""Read-only reconciliation of a saved first Upbit buy; never submits orders."""
import hashlib
import json
import math
from pathlib import Path
from trading.orders import guard_path, read_order_with_retry, confirmed_fill


def read_guard():
    path = guard_path()
    if not path.is_file():
        raise ValueError('복구할 주문 기록이 없습니다.')
    raw = path.read_bytes()
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError('복구 기록 형식이 잘못되었습니다.')
    return data, hashlib.sha256(raw).hexdigest()


def number(value):
    result = float(value)
    if not math.isfinite(result) or result < 0:
        raise ValueError('거래소 수치가 유효하지 않습니다.')
    return result


async def reconcile(client, user_id):
    """Only recover first buys. Reject external sells, locked assets and mixed holdings."""
    import asyncio
    guard, digest = read_guard()
    if guard.get('owner_user_id') != user_id:
        raise PermissionError('이 주문의 대표 계정만 복구할 수 있습니다.')
    if guard.get('event') not in {'buy_pending', 'holding'}:
        raise ValueError('주문 ID가 있는 매수/보유 기록만 지원합니다. 기록을 삭제하지 마세요.')
    if number(guard.get('prior_quantity', 0)) != 0:
        raise ValueError('추가 매수 기록은 개별 대조가 필요합니다.')
    order_id = guard.get('order_uuid')
    ticker = guard.get('ticker', '')
    if not isinstance(order_id, str) or not order_id or not ticker.startswith('KRW-'):
        raise ValueError('저장된 주문 ID/종목을 확인할 수 없습니다.')
    order = await read_order_with_retry(client, order_id)
    if (order.get('uuid') != order_id or order.get('market') != ticker
            or order.get('side') != 'bid'):
        raise ValueError('주문 ID·종목·매수 구분이 저장 기록과 다릅니다.')
    filled = confirmed_fill(order)
    if number(order.get('remaining_volume', 0) or 0) != 0:
        raise ValueError('잔여 미체결 수량이 있습니다.')
    balances = await asyncio.wait_for(asyncio.to_thread(client.get_balances), timeout=15)
    if not isinstance(balances, list):
        raise ValueError('실제 계좌 잔고 조회에 실패했습니다.')
    rows = [r for r in balances if r.get('currency') == ticker.split('-', 1)[1]]
    if len(rows) != 1:
        raise ValueError('거래소 보유 종목을 확인할 수 없습니다.')
    row = rows[0]
    qty, locked = number(row.get('balance', 0)), number(row.get('locked', 0))
    if locked != 0 or not math.isclose(qty, filled['quantity'], rel_tol=0, abs_tol=1e-8):
        raise ValueError('주문 체결량과 실제 가용 수량이 다르거나 잠긴 수량이 있습니다.')
    open_orders = await read_order_with_retry(client, ticker, state='wait', expect_list=True)
    if open_orders:
        raise ValueError('같은 종목에 미체결 주문이 있습니다.')
    _, after = read_guard()
    if after != digest:
        raise ValueError('조회 도중 주문 기록이 바뀌었습니다. 다시 확인하세요.')
    summary = {
        'ticker': ticker, 'quantity': filled['quantity'],
        'funds': filled['funds'], 'buyFee': filled['fee'],
        'entryCost': filled['funds'] + filled['fee'],
        'averagePrice': filled['funds'] / filled['quantity'],
        'orderState': filled['state'], 'inspectionId': digest,
        'cashBalance': number(next((r.get('balance', 0) for r in balances if r.get('currency') == 'KRW'), 0)),
        'historicalPeakAvailable': False,
    }
    return summary, guard
