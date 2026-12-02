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
    if guard.get('exchange', 'upbit') not in {'upbit','bithumb'}:
        raise ValueError('지원하지 않는 거래소의 복구 기록입니다.')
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
    if guard.get('exchange', 'upbit') == 'bithumb':
        reserved = await read_order_with_retry(client, ticker, state='watch', expect_list=True)
        if reserved:
            raise ValueError('같은 종목에 예약 주문이 있습니다.')
    _, after = read_guard()
    if after != digest:
        raise ValueError('조회 도중 주문 기록이 바뀌었습니다. 다시 확인하세요.')
    summary = {
        'exchange': guard.get('exchange', 'upbit'),
        'ticker': ticker, 'quantity': filled['quantity'],
        'funds': filled['funds'], 'buyFee': filled['fee'],
        'entryCost': filled['funds'] + filled['fee'],
        'averagePrice': filled['funds'] / filled['quantity'],
        'orderState': filled['state'], 'inspectionId': digest,
        'cashBalance': number(next((r.get('balance', 0) for r in balances if r.get('currency') == 'KRW'), 0)),
        'historicalPeakAvailable': False,
    }
    return summary, guard


async def reconcile_flat(client, user_id):
    """Prove a saved first buy is terminal and the account is now flat.

    This proves absence of holdings, not the price/reason of an external disposal.
    It never fabricates an exit trade, profit, fee, or a win for the scorecard.
    """
    import asyncio
    guard, digest = read_guard()
    if guard.get('owner_user_id') != user_id:
        raise PermissionError('이 주문의 대표 계정만 대조할 수 있습니다.')
    if (guard.get('exchange', 'upbit') != 'upbit'
            or guard.get('event') not in {'buy_pending','holding'}
            or number(guard.get('prior_quantity', 0)) != 0):
        raise ValueError('업비트 첫 매수 기록의 외부 정리만 지원합니다.')
    ticker, order_id = guard.get('ticker', ''), guard.get('order_uuid')
    if not isinstance(ticker, str) or not ticker.startswith('KRW-') or not isinstance(order_id, str) or not order_id:
        raise ValueError('저장된 종목 또는 주문 ID가 없습니다.')
    order = await read_order_with_retry(client, order_id)
    if order.get('uuid') != order_id or order.get('market') != ticker or order.get('side') != 'bid':
        raise ValueError('저장한 매수 주문과 조회한 주문이 다릅니다.')
    confirmed_fill(order)
    # confirmed_fill requires a terminal done/cancel state and consistent actual fills.
    # Historical remaining_volume can be omitted/null for quote-sized buys, or
    # nonzero for a cancelled remainder. Current balances and both open-order
    # states below, rather than a historical remainder, prove the account is flat.
    balances = await asyncio.wait_for(asyncio.to_thread(client.get_balances), timeout=15)
    if not isinstance(balances, list) or not balances:
        raise ValueError('실제 잔고 조회를 확인할 수 없습니다.')
    currency = ticker.split('-',1)[1]
    rows = [r for r in balances if r.get('currency') == currency]
    if len(rows) > 1 or any(number(r['balance']) != 0 or number(r['locked']) != 0 for r in rows):
        raise ValueError('보유 또는 잠긴 수량이 남아 있습니다. 기록을 정리하지 않습니다.')
    cash = [r for r in balances if r.get('currency') == 'KRW']
    if len(cash) != 1:
        raise ValueError('원화 잔고를 확인할 수 없습니다.')
    for state in ('wait','watch'):
        pending = await read_order_with_retry(client, ticker, state=state, expect_list=True)
        if pending:
            raise ValueError('미체결 또는 예약 주문이 남아 있습니다.')
    _, after = read_guard()
    if after != digest:
        raise ValueError('조회 중 주문 기록이 바뀌었습니다. 다시 조회하세요.')
    return {'ticker':ticker, 'quantity':0, 'cashBalance':number(cash[0]['balance']),
            'inspectionId':digest, 'externalDisposal':True,
            'realizedPnl':None, 'ordersSubmitted':False}, guard
