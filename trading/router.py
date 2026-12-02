from trading.entry_policy import ENTRY_POLICY_VERSION
from fastapi import APIRouter, Depends, Header
from pydantic import BaseModel, ConfigDict, Field
from fastapi import HTTPException
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session
import asyncio
import os
import math
import pyupbit
from trading.upbit_client import UpbitClient

from auth.router import get_current_user
from database.session import get_db
from trading.binance_client import build_binance_account_summary, check_binance_key, clean_key as clean_binance_key
from trading.bithumb_client import BithumbClient, build_bithumb_account_summary, check_bithumb_key, clean_key as clean_bithumb_key
from trading.engine import bot_state, TradingState, scalping_loop, log_trade, get_current_price, calculate_profit_protection_price, calculate_profit_protection_yield, net_yield, price_for_net_yield, position_net_value, sell_current_position, exchange_fee_rate
from trading.performance import compute_performance
from database.models import TradeRecord
from trading.network import configured_server_ip, verify_server_ip
from trading.orders import recovery_required

router = APIRouter(prefix="/api/finance", tags=["finance"])
ENGINE_CONTROL_LOCK = asyncio.Lock()
ENGINE_TASK = None

class StartConfig(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    accessKey: str = ""
    secretKey: str = ""
    targetYield: float
    stopLossYield: float = 0.994
    exitMode: str = "fixed"
    trailingStartYield: float = 1.005
    trailingDropPct: float = 0.003
    investmentMode: str = "fixed"
    investmentAmount: float = Field(default=50000.0, gt=0)
    investmentRatio: float = Field(default=0.5, gt=0, le=1)
    entryMode: str = "single"
    entrySlices: int = 1
    addEntryDropPct: float = 0.005
    autoRestartAfterProfit: bool = True
    rotateExistingAccepted: bool = False
    tickerMode: str = "auto"
    selectedTicker: str = "KRW-BTC"
    tradingMode: str = "practice"
    realAccepted: bool = False

class ManualTrade(BaseModel):
    type: str
    amount: float

class UpbitKeyCheck(BaseModel):
    accessKey: str = ""
    secretKey: str = ""

class BinanceKeyCheck(BaseModel):
    accessKey: str = ""
    secretKey: str = ""
    testnet: bool = True

class BithumbKeyCheck(BaseModel):
    accessKey: str = ""
    secretKey: str = ""

def clean_api_key(value: str) -> str:
    return (value or "").strip().replace("\u200b", "").replace("\ufeff", "")

def user_can_real_trade(user) -> bool:
    return user.role == "owner" or user.plan in ["trading_pro", "ultimate"]

@router.get("/server-ip")
async def server_ip():
    public_ip, source = configured_server_ip()
    return {
        "status": "success" if public_ip else "error",
        "server_ip": public_ip,
        "source": source,
        "configured": bool(public_ip),
        "is_fixed": False,
        "message": "IP 설정만으로 고정 여부를 증명할 수 없습니다. 실제 발신 IP 비교와 AWS 고정 IP 연결을 확인하세요.",
    }

router.add_api_route("/server-ip/verify", verify_server_ip, methods=["GET"])

def explain_upbit_auth_error(raw_error) -> str:
    text = str(raw_error or "")
    lowered = text.lower()
    if "out_of_scope" in lowered or "permission" in lowered:
        return "API 키 권한이 부족합니다. 업비트 Open API에서 자산조회·주문조회·주문하기 권한을 켜야 합니다."
    if "invalid_access_key" in lowered or "no_authorization" in lowered:
        return "Access Key가 맞지 않거나 만료된 키입니다. 업비트에서 새 키를 발급해 다시 입력하세요."
    if "jwt" in lowered or "signature" in lowered or "secret" in lowered:
        return "Secret Key가 맞지 않거나 복사 중 공백/누락이 있습니다. Secret Key는 재확인이 불가하므로 새 키 발급이 가장 안전합니다."
    if "ip" in lowered or "blocked" in lowered or "not allowed" in lowered:
        return "허용 IP가 맞지 않습니다. 업비트 Open API 키에 Zenthex 서버의 공인 IP를 등록해야 합니다."
    return "업비트 인증에 실패했습니다. 자산조회/주문 권한, 허용 IP, Access/Secret 복사 상태를 확인하세요."

def check_upbit_key(access_key: str, secret_key: str):
    upbit = UpbitClient(access_key, secret_key)
    balances = upbit.get_balances()
    if balances is None:
        return None, None, "업비트가 잔고 정보를 반환하지 않았습니다. 대부분 허용 IP 불일치, 권한 부족, 키 복사 오류입니다."
    if isinstance(balances, dict):
        return None, balances, explain_upbit_auth_error(balances)
    if not isinstance(balances, list):
        return None, balances, explain_upbit_auth_error(balances)
    krw_balance = 0.0
    for row in balances:
        if row.get("currency") == "KRW":
            krw_balance = float(row.get("balance") or 0)
            break
    return upbit, krw_balance, None

def build_upbit_account_summary(upbit):
    balances = upbit.get_balances()
    if balances is None or isinstance(balances, dict) or not isinstance(balances, list):
        return None, explain_upbit_auth_error(balances)

    cash_balance = 0.0
    coin_value = 0.0
    invested_value = 0.0
    positions = []
    for row in balances:
        currency = row.get("currency")
        qty = float(row.get("balance") or 0)
        locked = float(row.get("locked") or 0)
        total_qty = qty + locked
        if currency == "KRW":
            cash_balance = qty
            continue
        if not currency or total_qty <= 0:
            continue
        ticker = f"KRW-{currency}"
        price = pyupbit.get_current_price(ticker) or 0
        if not price:
            continue
        avg_price = float(row.get("avg_buy_price") or 0)
        valuation = total_qty * float(price)
        if valuation < 1:
            continue
        entry_value = avg_price * total_qty if avg_price else 0
        pnl = valuation - entry_value if entry_value else 0
        pnl_pct = pnl / entry_value if entry_value else 0
        invested_value += entry_value
        coin_value += valuation
        positions.append({
            "ticker": ticker,
            "qty": total_qty,
            "availableQty": qty,
            "lockedQty": locked,
            "avgBuyPrice": avg_price,
            "entryKrw": entry_value,
            "currentPrice": float(price),
            "valuation": valuation,
            "pnl": pnl,
            "pnlPct": pnl_pct,
            "targetPrice": 0,
            "stopPrice": 0,
            "status": "UPBIT HOLDING",
        })

    positions.sort(key=lambda item: item["valuation"], reverse=True)
    est_balance = cash_balance + coin_value
    total_pnl = coin_value - invested_value if invested_value else 0
    total_pnl_pct = total_pnl / invested_value if invested_value else 0
    return {
        "cashBalance": cash_balance,
        "coinValue": coin_value,
        "estBalance": est_balance,
        "investedValue": invested_value,
        "totalPnl": total_pnl,
        "totalPnlPct": total_pnl_pct,
        "positions": positions,
    }, None

def run_upbit_key_validation(config: UpbitKeyCheck, Authorization: str, db: Session, purpose: str):
    if not Authorization:
        return {"status": "error", "message": f"키 {purpose}은 로그인 후 사용할 수 있습니다.", "verified": False}
    user = get_current_user(Authorization.replace("Bearer ", ""), db)
    if not user_can_real_trade(user):
        return {"status": "error", "message": f"키 {purpose}과 실거래는 Trading Pro 또는 Ultimate 구독 권한이 필요합니다.", "verified": False}

    access_key = clean_api_key(config.accessKey)
    secret_key = clean_api_key(config.secretKey)
    if not access_key or not secret_key:
        return {"status": "error", "message": "업비트 Access Key와 Secret Key를 모두 입력해야 합니다.", "verified": False}

    try:
        _, krw_balance, auth_error = check_upbit_key(access_key, secret_key)
        if auth_error:
            return {
                "status": "error",
                "message": auth_error,
                "verified": False,
                "checklist": [
                    "업비트 Open API 권한에서 자산조회와 주문하기가 켜져 있는지 확인",
                    "출금 권한은 꺼져 있어야 함",
                    "키에 등록한 허용 IP가 Zenthex가 실행되는 서버의 공인 IP와 같은지 확인",
                    "Secret Key는 발급 직후 한 번만 보이므로 복사 실수 시 새 키 발급",
                ],
            }
        return {
            "status": "success",
            "message": f"업비트 키 {purpose} 성공. 조회 가능한 KRW 잔고는 약 {float(krw_balance or 0):,.0f}원입니다. 이제 실거래 시작을 누를 수 있습니다.",
            "verified": True,
        }
    except Exception as e:
        return {
            "status": "error",
            "message": explain_upbit_auth_error(e),
            "verified": False,
            "checklist": [
                "Access Key가 새로 발급한 키와 같은지 확인",
                "Secret Key 앞뒤 공백과 줄바꿈이 없는지 확인",
                "업비트 키의 허용 IP에 현재 배포 서버 공인 IP 등록",
                "자산조회/주문하기 권한 확인",
            ],
        }

@router.post("/check-key")
async def check_key(config: UpbitKeyCheck, Authorization: str = Header(None), db: Session = Depends(get_db)):
    return run_upbit_key_validation(config, Authorization, db, "진단")

@router.post("/verify-key")
async def verify_key(config: UpbitKeyCheck, Authorization: str = Header(None), db: Session = Depends(get_db)):
    return run_upbit_key_validation(config, Authorization, db, "인증")

@router.post("/account-summary")
async def account_summary(config: UpbitKeyCheck, Authorization: str = Header(None), db: Session = Depends(get_db)):
    if not Authorization:
        return {"status": "error", "message": "업비트 잔고 조회는 로그인 후 사용할 수 있습니다."}
    user = get_current_user(Authorization.replace("Bearer ", ""), db)
    if not user_can_real_trade(user):
        return {"status": "error", "message": "업비트 잔고 조회는 Trading Pro 또는 Ultimate 구독 권한이 필요합니다."}

    access_key = clean_api_key(config.accessKey)
    secret_key = clean_api_key(config.secretKey)
    if not access_key or not secret_key:
        return {"status": "error", "message": "업비트 Access Key와 Secret Key를 모두 입력해야 합니다."}

    try:
        upbit = UpbitClient(access_key, secret_key)
        summary, error = await asyncio.to_thread(build_upbit_account_summary, upbit)
        if error:
            return {"status": "error", "message": error}
        return {"status": "success", "message": "업비트 잔고와 수익률을 불러왔습니다.", **summary}
    except Exception as e:
        return {"status": "error", "message": explain_upbit_auth_error(e)}

def require_trading_permission(Authorization: str, db: Session):
    if not Authorization:
        raise HTTPException(status_code=401, detail="Trading 연결은 로그인 후 사용할 수 있습니다.")
    user = get_current_user(Authorization.replace("Bearer ", ""), db)
    if not user_can_real_trade(user):
        raise HTTPException(status_code=403, detail="Trading 연결은 Trading Pro 또는 Ultimate 구독 권한이 필요합니다.")
    return user

@router.post("/binance/check-key")
async def binance_check_key(config: BinanceKeyCheck, Authorization: str = Header(None), db: Session = Depends(get_db)):
    require_trading_permission(Authorization, db)
    access_key = clean_binance_key(config.accessKey)
    secret_key = clean_binance_key(config.secretKey)
    if not access_key or not secret_key:
        return {"status": "error", "message": "Binance API Key와 Secret Key를 모두 입력해야 합니다.", "verified": False}
    return await asyncio.to_thread(check_binance_key, access_key, secret_key, config.testnet)

@router.post("/binance/verify-key")
async def binance_verify_key(config: BinanceKeyCheck, Authorization: str = Header(None), db: Session = Depends(get_db)):
    require_trading_permission(Authorization, db)
    access_key = clean_binance_key(config.accessKey)
    secret_key = clean_binance_key(config.secretKey)
    if not access_key or not secret_key:
        return {"status": "error", "message": "Binance API Key와 Secret Key를 모두 입력해야 합니다.", "verified": False}
    return await asyncio.to_thread(check_binance_key, access_key, secret_key, config.testnet)

@router.post("/binance/account-summary")
async def binance_account_summary(config: BinanceKeyCheck, Authorization: str = Header(None), db: Session = Depends(get_db)):
    require_trading_permission(Authorization, db)
    access_key = clean_binance_key(config.accessKey)
    secret_key = clean_binance_key(config.secretKey)
    if not access_key or not secret_key:
        return {"status": "error", "message": "Binance API Key와 Secret Key를 모두 입력해야 합니다."}
    return await asyncio.to_thread(build_binance_account_summary, access_key, secret_key, config.testnet)

@router.post("/bithumb/check-key")
async def bithumb_check_key(config: BithumbKeyCheck, Authorization: str = Header(None), db: Session = Depends(get_db)):
    require_trading_permission(Authorization, db)
    access_key = clean_bithumb_key(config.accessKey)
    secret_key = clean_bithumb_key(config.secretKey)
    if not access_key or not secret_key:
        return {"status": "error", "message": "빗썸 API Key와 Secret Key를 모두 입력해야 합니다.", "verified": False}
    return await asyncio.to_thread(check_bithumb_key, access_key, secret_key)

@router.post("/bithumb/verify-key")
async def bithumb_verify_key(config: BithumbKeyCheck, Authorization: str = Header(None), db: Session = Depends(get_db)):
    require_trading_permission(Authorization, db)
    access_key = clean_bithumb_key(config.accessKey)
    secret_key = clean_bithumb_key(config.secretKey)
    if not access_key or not secret_key:
        return {"status": "error", "message": "빗썸 API Key와 Secret Key를 모두 입력해야 합니다.", "verified": False}
    return await asyncio.to_thread(check_bithumb_key, access_key, secret_key)

@router.post("/bithumb/account-summary")
async def bithumb_account_summary(config: BithumbKeyCheck, Authorization: str = Header(None), db: Session = Depends(get_db)):
    require_trading_permission(Authorization, db)
    access_key = clean_bithumb_key(config.accessKey)
    secret_key = clean_bithumb_key(config.secretKey)
    if not access_key or not secret_key:
        return {"status": "error", "message": "빗썸 API Key와 Secret Key를 모두 입력해야 합니다."}
    return await asyncio.to_thread(build_bithumb_account_summary, access_key, secret_key)

@router.post("/start")
async def start_bot(config: StartConfig, Authorization: str = Header(None), db: Session = Depends(get_db)):
    async with ENGINE_CONTROL_LOCK:
        return await _start_bot(config, Authorization, db)


async def _start_bot(config: StartConfig, Authorization: str | None, db: Session):
    global ENGINE_TASK
    # This version has one engine. Never overwrite another running or paused position.
    if ENGINE_TASK is not None and not ENGINE_TASK.done():
        raise HTTPException(status_code=409, detail="기존 엔진이 종료 중이거나 실행 중입니다.")
    if bot_state.held_btc > 0 or bot_state.avg_buy_price > 0:
        raise HTTPException(status_code=409, detail="보유 상태를 초기화할 수 없습니다. 기존 엔진 보유 수량을 먼저 확인하세요.")
    if config.tradingMode not in {"practice", "real", "bithumb_real"}:
        raise HTTPException(status_code=400, detail="지원하지 않는 거래 모드입니다. Binance 자동주문/선물은 구현되지 않았습니다.")
    if config.tradingMode == "bithumb_real":
        raise HTTPException(status_code=409, detail="이번 수정본은 업비트 체결 확인만 지원합니다. 빗썸은 조회/키 확인만 가능합니다.")
    if recovery_required():
        raise HTTPException(status_code=409, detail="이전 실주문/보유 기록이 남아 있습니다. 거래소와 기록을 대조하기 전 새 엔진을 시작할 수 없습니다.")
    if config.tradingMode in {"real", "bithumb_real"}:
        user = require_trading_permission(Authorization, db)
        if user.role != "owner":
            raise HTTPException(status_code=403, detail="사용자별 독립 엔진 검증 전까지 실거래는 대표 개인 검증만 가능합니다.")
        if os.getenv("ZENTHEX_ENABLE_LIVE_TRADING", "false").lower() != "true":
            raise HTTPException(status_code=403, detail="실거래 검증 잠금 상태입니다. 서버에서 실거래 시작이 비활성화되어 있습니다. 대표의 주문 처리 검증 후 활성화가 필요합니다.")
        if not config.realAccepted:
            raise HTTPException(status_code=400, detail="실거래 위험 확인이 필요합니다.")
        if config.investmentMode == "rotate_holdings":
            raise HTTPException(status_code=400, detail="기존 보유 코인 정리는 주문 체결 검증 전까지 사용할 수 없습니다.")
        ip_check = await verify_server_ip()
        if not ip_check["matches"]:
            raise HTTPException(status_code=409, detail=ip_check["message"])
    if bot_state.state not in [TradingState.STOPPED, TradingState.ERROR]:
        return {"status": "error", "message": "Bot is already running"}

    # Risk Manager: 손익비 검증 (모든 수익률은 수수료 차감 실수익 기준)
    requested_target = max(float(config.targetYield or 1.008), 1.003)
    requested_stop = min(max(float(config.stopLossYield or 0.994), 0.95), 0.999)
    requested_exit = config.exitMode if config.exitMode in ["fixed", "trailing"] else "fixed"
    requested_drop = min(max(float(config.trailingDropPct or 0.003), 0.0015), 0.05)
    if requested_exit == "fixed" and (requested_target - 1.0) < (1.0 - requested_stop):
        return {
            "status": "error",
            "message": (
                f"손익비 부족: 목표 +{(requested_target - 1.0) * 100:.1f}%보다 손절 -{(1.0 - requested_stop) * 100:.1f}%가 더 큽니다. "
                "이 설정은 10번 중 절반 이상 이겨도 손실이 쌓일 수 있습니다. 목표를 손절폭 이상으로 올리거나 손절폭을 줄이세요."
            ),
        }
    if requested_exit == "trailing" and requested_drop >= (max(config.trailingStartYield or requested_target, requested_target) - 1.0):
        return {
            "status": "error",
            "message": "추적 익절 설정 오류: 고점 대비 하락폭이 추적 시작 수익률보다 커서 익절이 손실로 끝날 수 있습니다. 하락폭을 줄이거나 시작 수익률을 올리세요.",
        }

    bot_state.target_yield = requested_target
    bot_state.stop_loss_yield = requested_stop
    bot_state.recovery_manage_only = False
    bot_state.daily_max_loss_pct = 0.015
    bot_state.max_consecutive_loss = 2
    bot_state.exit_mode = config.exitMode if config.exitMode in ["fixed", "trailing"] else "fixed"
    bot_state.trailing_start_yield = max(config.trailingStartYield, 1.003)
    bot_state.trailing_drop_pct = requested_drop
    bot_state.profit_protect_start_yield = 1.003
    bot_state.breakeven_protect_yield = 1.0005
    bot_state.peak_yield = 1.0
    bot_state.investment_mode = config.investmentMode if config.investmentMode in ["all_krw", "fixed", "ratio", "rotate_holdings"] else "fixed"
    bot_state.investment_amount = config.investmentAmount
    bot_state.investment_ratio = config.investmentRatio
    bot_state.entry_mode = config.entryMode if config.entryMode in ["single", "split"] else "single"
    bot_state.entry_slices = min(max(int(config.entrySlices or 1), 1), 10) if bot_state.entry_mode == "split" else 1
    bot_state.add_entry_drop_pct = min(max(float(config.addEntryDropPct or 0.002), 0.001), 0.05)
    bot_state.auto_restart_after_profit = bool(config.autoRestartAfterProfit)
    bot_state.ticker_mode = config.tickerMode if config.tickerMode in ["auto", "manual"] else "auto"
    bot_state.selected_ticker = config.selectedTicker if config.selectedTicker.startswith("KRW-") else "KRW-BTC"
    bot_state.trading_mode = config.tradingMode if config.tradingMode in ["practice", "real", "bithumb_real"] else "practice"
    bot_state.exchange = "bithumb" if bot_state.trading_mode == "bithumb_real" else "upbit"
    bot_state.fee_rate = exchange_fee_rate(bot_state.exchange)
    bot_state.entry_cost_krw = 0
    bot_state.owner_user_id = None
    if Authorization:
        try:
            bot_state.owner_user_id = get_current_user(Authorization.replace("Bearer ", ""), db).id
        except Exception:
            bot_state.owner_user_id = None
    bot_state.consecutive_loss_count = 0
    bot_state.held_btc = 0
    bot_state.avg_buy_price = 0
    bot_state.entry_krw = 0
    bot_state.entry_count = 0
    bot_state.planned_total_krw = 0
    bot_state.upbit = None
    bot_state.is_real_key = False
    bot_state.last_order_uuid = ""
    bot_state.last_order_side = ""
    bot_state.last_order_status = "대기"
    bot_state.rotate_existing_accepted = config.rotateExistingAccepted
    bot_state.rotated_holdings = False
    if bot_state.entry_mode == "split":
        bot_state.risk_rule = f"리스크: 총 투자금을 {bot_state.entry_slices}회로 나누되 하락 추가매수 금지, 평균가 대비 +{bot_state.add_entry_drop_pct * 100:.1f}% 수익 방향 확인 시 추가 진입, 손절 {(bot_state.stop_loss_yield - 1.0) * 100:.2f}%, 일일 손실 1.5%, 연속 손절 2회 제한"
    else:
        bot_state.risk_rule = f"리스크: 최소 주문 5,000원, 하락 추가매수 금지, 손절 {(bot_state.stop_loss_yield - 1.0) * 100:.2f}%, 일일 최대 손실 1.5%, 연속 손절 2회 제한"
    if bot_state.exit_mode == "trailing":
        restart_note = " 익절 후 자동 재탐색을 켜서 다음 상승 후보를 다시 찾습니다." if bot_state.auto_restart_after_profit else " 익절 후 엔진을 종료합니다."
        bot_state.exit_rule = f"매도: 수수료 차감 실수익 +{(bot_state.trailing_start_yield - 1.0) * 100:.2f}% 이상부터 계속 오르면 보유하고, 최고 수익률에서 {(bot_state.trailing_drop_pct) * 100:.2f}%p 밀리면 수익보호 매도.{restart_note}"
    else:
        restart_note = " 이후 자동 재탐색을 켜서 다음 상승 후보를 다시 찾습니다." if bot_state.auto_restart_after_profit else " 이후 엔진을 종료합니다."
        bot_state.exit_rule = f"매도: 수수료 차감 실수익 +{(bot_state.target_yield - 1.0) * 100:.2f}% 도달 시 전량 매도.{restart_note} 단, 실수익 +{(bot_state.profit_protect_start_yield - 1.0) * 100:.2f}% 이상을 찍으면 보호가를 수수료 포함 본전(+{(bot_state.breakeven_protect_yield - 1.0) * 100:.2f}%) 위로 올려 손실 전환을 방어"

    bot_state.exit_rule += " 힘 약화 청산은 체결 후 완료된 1분봉 4개를 관찰한 뒤 판단하며, 기존 손절·수익보호는 계속 감시합니다."

    if bot_state.trading_mode in ["real", "bithumb_real"]:
        if not Authorization:
            return {"status": "error", "message": "실거래는 로그인 후 Trading Pro 또는 Ultimate 구독이 필요합니다."}
        user = get_current_user(Authorization.replace("Bearer ", ""), db)
        if not user_can_real_trade(user):
            return {"status": "error", "message": "실거래는 Trading Pro 또는 Ultimate 구독 후 사용할 수 있습니다."}
        if not config.realAccepted:
            return {"status": "error", "message": "실거래 위험 확인 체크가 필요합니다."}
        if bot_state.investment_mode == "rotate_holdings" and not config.rotateExistingAccepted:
            return {"status": "error", "message": "보유 코인 정리 후 재진입은 별도 위험 확인 체크가 필요합니다."}
        if bot_state.trading_mode == "bithumb_real":
            access_key = clean_bithumb_key(config.accessKey)
            secret_key = clean_bithumb_key(config.secretKey)
        else:
            access_key = clean_api_key(config.accessKey)
            secret_key = clean_api_key(config.secretKey)
        if not access_key or not secret_key:
            exchange_name = "빗썸" if bot_state.exchange == "bithumb" else "업비트"
            return {"status": "error", "message": f"{exchange_name} Access Key와 Secret Key가 필요합니다."}
        try:
            if bot_state.exchange == "bithumb":
                result = await asyncio.to_thread(check_bithumb_key, access_key, secret_key)
                if result.get("status") != "success":
                    log_trade(f"[Bithumb Auth Error] {result.get('message')}")
                    return {"status": "error", "message": result.get("message") or "빗썸 키 인증 실패"}
                bot_state.upbit = BithumbClient(access_key, secret_key)
                bot_state.balance = float(result.get("cashBalance") or 0)
                log_trade("[Real Mode] 빗썸 실거래 모드가 활성화되었습니다. 출금 권한 없는 API 키만 사용하세요.")
            else:
                upbit, real_krw, auth_error = check_upbit_key(access_key, secret_key)
                if auth_error:
                    log_trade(f"[Real Auth Error] {auth_error}")
                    return {"status": "error", "message": auth_error}
                bot_state.upbit = upbit
                bot_state.balance = float(real_krw or 0)
                log_trade("[Real Mode] 업비트 실거래 모드가 활성화되었습니다. 출금 권한 없는 API 키만 사용하세요.")
            bot_state.is_real_key = True
        except Exception as e:
            was_bithumb = bot_state.exchange == "bithumb"
            bot_state.trading_mode = "practice"
            bot_state.exchange = "upbit"
            bot_state.is_real_key = False
            message = str(e) if was_bithumb else explain_upbit_auth_error(e)
            log_trade(f"[Real Auth Error] {message} / raw={e}")
            return {"status": "error", "message": message}
    else:
        bot_state.balance = max(bot_state.balance, 1000000.0)
        log_trade("[Practice Mode] 전략 체험 모드로 시작합니다.")

    bot_state.state = TradingState.IDLE
    ENGINE_TASK = asyncio.create_task(scalping_loop())
    return {"status": "success", "message": "Signal Guard Started", "tradingMode": bot_state.trading_mode}

@router.post("/manual_trade")
async def manual_trade(trade: ManualTrade, Authorization: str = Header(None), db: Session = Depends(get_db)):
    require_real_status_permission(Authorization, db)
    if bot_state.trading_mode in {"real", "bithumb_real"} or bot_state.is_real_key:
        raise HTTPException(status_code=409, detail="실거래 상태는 체험용 수동 주문으로 변경할 수 없습니다.")
    if ENGINE_TASK is not None and not ENGINE_TASK.done():
        raise HTTPException(status_code=409, detail="엔진 실행 중에는 체험 수동 주문을 사용할 수 없습니다.")
    if trade.type not in {"buy", "sell"} or not math.isfinite(trade.amount) or trade.amount <= 0:
        raise HTTPException(status_code=400, detail="양수 주문 금액과 buy/sell 구분이 필요합니다.")
    current_price = get_current_price(bot_state.active_ticker)
    if current_price <= 0:
        raise HTTPException(status_code=503, detail="현재가 조회 실패로 주문하지 않았습니다.")
    if trade.type == "buy" and bot_state.balance >= trade.amount:
        bot_state.held_btc += (trade.amount / current_price) * (1.0 - bot_state.fee_rate)
        bot_state.avg_buy_price = current_price
        bot_state.entry_cost_krw += trade.amount
        bot_state.balance -= trade.amount
        log_trade(f"[Manual Buy] {bot_state.active_ticker} {trade.amount:,.0f}원 진입")
    elif trade.type == "sell" and bot_state.held_btc > 0:
        sell_amount = (bot_state.held_btc * current_price) * (1.0 - bot_state.fee_rate)
        bot_state.balance += sell_amount
        bot_state.held_btc = 0
        bot_state.avg_buy_price = 0
        bot_state.entry_cost_krw = 0
        log_trade(f"[Manual Sell] {bot_state.active_ticker} 전량 매도")
    else:
        log_trade("[Manual Trade] 주문 조건이 맞지 않습니다.")
    return {"status": "success"}

def require_real_status_permission(Authorization: str | None, db: Session):
    if bot_state.trading_mode not in {"real", "bithumb_real"} and not bot_state.is_real_key:
        return None
    if not Authorization:
        raise HTTPException(status_code=401, detail="실거래 상태 조회는 로그인이 필요합니다.")
    user = get_current_user(Authorization.replace("Bearer ", ""), db)
    if not user_can_real_trade(user):
        raise HTTPException(status_code=403, detail="실거래 상태 조회는 Trading Pro 또는 Ultimate 권한이 필요합니다.")
    if user.id != bot_state.owner_user_id:
        raise HTTPException(status_code=403, detail="본인이 시작한 거래 엔진만 조회하거나 제어할 수 있습니다.")
    return user

@router.post("/stop")
async def stop_bot(Authorization: str = Header(None), db: Session = Depends(get_db)):
    require_real_status_permission(Authorization, db)
    if bot_state.state in {TradingState.BUYING, TradingState.SELLING}:
        raise HTTPException(status_code=409, detail="주문 처리 중입니다. 체결 확인 후 다시 정지하세요.")
    bot_state.state = TradingState.STOPPED
    bot_state.decision_note = "사용자가 엔진을 일시정지했습니다. 보유 코인은 매도하지 않고 유지합니다."
    log_trade("[User Pause] 사용자 요청으로 엔진을 일시정지합니다. 보유 코인은 매도하지 않습니다.")
    return {"status": "success", "message": "Bot Engine Paused. Holdings were not sold."}

@router.post("/sell-and-stop")
async def sell_and_stop_bot(Authorization: str = Header(None), db: Session = Depends(get_db)):
    require_real_status_permission(Authorization, db)
    if ENGINE_TASK is not None and not ENGINE_TASK.done():
        raise HTTPException(status_code=409, detail="먼저 일시정지하고 엔진 처리가 끝난 뒤 매도 후 종료를 실행하세요.")
    if bot_state.state in {TradingState.BUYING, TradingState.SELLING}:
        raise HTTPException(status_code=409, detail="주문 처리 중입니다. 중복 주문을 차단했습니다.")
    current_price = get_current_price(bot_state.active_ticker) or 0
    sell_qty = float(bot_state.held_btc or 0)

    if sell_qty <= 0:
        bot_state.state = TradingState.STOPPED
        bot_state.decision_note = "매도할 Zenthex 보유 수량이 없어 엔진만 종료했습니다."
        log_trade("[User Sell Exit] 매도할 Zenthex 보유 수량이 없어 엔진만 종료합니다.")
        return {"status": "success", "message": "매도할 Zenthex 보유 수량이 없어 엔진만 종료했습니다."}

    bot_state.state = TradingState.SELLING
    bot_state.decision_note = "사용자 요청으로 현재 Zenthex 보유 수량을 시장가 매도한 뒤 엔진을 종료합니다."
    try:
        if bot_state.trading_mode in ["real", "bithumb_real"]:
            if not bot_state.upbit:
                bot_state.state = TradingState.ERROR
                exchange_name = "빗썸" if bot_state.trading_mode == "bithumb_real" else "업비트"
                return {"status": "error", "message": f"실거래 연결 정보가 없어 시장가 매도를 실행할 수 없습니다. {exchange_name}에서 직접 보유 수량을 확인하세요."}
        ok, realized_pct = await sell_current_position("사용자 매도 후 종료", "USER SELL EXIT", current_price)
        if not ok:
            bot_state.state = TradingState.ERROR
            return {"status": "error", "message": "매도 주문에 실패했습니다. 거래소에서 보유 수량을 직접 확인하세요."}
        bot_state.state = TradingState.STOPPED
        return {"status": "success", "message": f"현재 Zenthex 보유 수량을 시장가 매도하고 엔진을 종료했습니다. 수수료 차감 실수익 {realized_pct:+.2f}%"}
    except Exception as exc:
        bot_state.state = TradingState.ERROR
        log_trade(f"[User Sell Exit Error] {exc}")
        return {"status": "error", "message": f"전량 매도 후 종료 중 오류가 발생했습니다: {exc}"}

@router.get("/status")
async def status(Authorization: str = Header(None), db: Session = Depends(get_db)):
    require_real_status_permission(Authorization, db)
    current_price = await asyncio.to_thread(get_current_price, bot_state.active_ticker) or 0
    if not current_price and bot_state.held_btc > 0:
        raise HTTPException(503, "현재 시세 조회 실패. 수익률을 계산할 수 없습니다. 거래소에서 주문·보유 상태를 확인하세요.")
    coin_value = bot_state.held_btc * current_price if bot_state.held_btc > 0 else 0
    est_balance = bot_state.balance + coin_value
    current_yield = (net_yield(current_price) - 1.0) if bot_state.avg_buy_price else 0
    target_price = price_for_net_yield(bot_state.target_yield) if bot_state.avg_buy_price else 0
    stop_price = calculate_profit_protection_price() if bot_state.avg_buy_price else 0
    protection_yield = calculate_profit_protection_yield()
    initial_balance = bot_state.initial_daily_balance or bot_state.balance or 0
    total_pnl = est_balance - initial_balance if initial_balance else 0
    total_pnl_pct = (total_pnl / initial_balance) if initial_balance else 0
    position_pnl = position_net_value(current_price) - bot_state.entry_cost_krw if bot_state.entry_cost_krw and coin_value else 0
    position_pnl_pct = (position_pnl / bot_state.entry_cost_krw) if bot_state.entry_cost_krw else current_yield
    positions = []
    if bot_state.trading_mode == "real" and bot_state.upbit:
        try:
            summary, _ = await asyncio.to_thread(build_upbit_account_summary, bot_state.upbit)
            if summary:
                positions = summary["positions"]
                for item in positions:
                    if item["ticker"] == bot_state.active_ticker:
                        item["targetPrice"] = target_price
                        item["stopPrice"] = stop_price
                        item["status"] = bot_state.state
                bot_state.balance = summary["cashBalance"]
                coin_value = summary["coinValue"]
                est_balance = summary["estBalance"]
                total_pnl = summary["totalPnl"]
                total_pnl_pct = summary["totalPnlPct"]
        except Exception:
            pass
    elif bot_state.trading_mode == "bithumb_real" and bot_state.upbit:
        try:
            balances = await asyncio.to_thread(bot_state.upbit.get_balances)
            if isinstance(balances, list):
                positions = []
                bot_state.balance = 0.0
                coin_value = 0.0
                invested_value = 0.0
                for row in balances:
                    currency = row.get("currency")
                    qty = float(row.get("balance") or 0) + float(row.get("locked") or 0)
                    if currency == "KRW":
                        bot_state.balance = float(row.get("balance") or 0)
                        continue
                    if not currency or qty <= 0:
                        continue
                    ticker = f"KRW-{currency}"
                    price_now = get_current_price(ticker)
                    avg_price = float(row.get("avg_buy_price") or 0)
                    valuation = qty * price_now if price_now else 0
                    entry_value = avg_price * qty if avg_price else 0
                    pnl = valuation - entry_value if entry_value else 0
                    pnl_pct = pnl / entry_value if entry_value else 0
                    coin_value += valuation
                    invested_value += entry_value
                    positions.append({
                        "ticker": ticker,
                        "qty": qty,
                        "avgBuyPrice": avg_price,
                        "entryKrw": entry_value,
                        "currentPrice": price_now,
                        "valuation": valuation,
                        "pnl": pnl,
                        "pnlPct": pnl_pct,
                        "targetPrice": target_price if ticker == bot_state.active_ticker else 0,
                        "stopPrice": stop_price if ticker == bot_state.active_ticker else 0,
                        "status": bot_state.state if ticker == bot_state.active_ticker else "BITHUMB HOLDING",
                    })
                est_balance = bot_state.balance + coin_value
                total_pnl = coin_value - invested_value if invested_value else 0
                total_pnl_pct = total_pnl / invested_value if invested_value else 0
        except Exception:
            pass
    if not positions and (bot_state.held_btc > 0 or bot_state.avg_buy_price > 0):
        positions.append({
            "ticker": bot_state.active_ticker,
            "qty": bot_state.held_btc,
            "avgBuyPrice": bot_state.avg_buy_price,
            "entryKrw": bot_state.entry_krw,
            "currentPrice": current_price,
            "valuation": coin_value,
            "pnl": position_pnl,
            "pnlPct": position_pnl_pct,
            "targetPrice": target_price,
            "stopPrice": stop_price,
            "peakYield": bot_state.peak_yield,
            "status": bot_state.state,
        })
    return {
        "isRunning": bot_state.state not in [TradingState.STOPPED, TradingState.ERROR],
        "recoveryRequired": recovery_required(),
        "priceAvailable": bool(current_price),
        "liveTradingEnabled": os.getenv("ZENTHEX_ENABLE_LIVE_TRADING", "false").lower() == "true",
        "state": bot_state.state,
        "isRealKey": bot_state.is_real_key,
        "tradingMode": bot_state.trading_mode,
        "activeTicker": bot_state.active_ticker,
        "tickerMode": bot_state.ticker_mode,
        "selectedTicker": bot_state.selected_ticker,
        "signalCandidates": bot_state.signal_candidates,
        "currentBtcPrice": current_price,
        "currentPrice": current_price,
        "balance": bot_state.balance,
        "estBalance": est_balance,
        "cashBalance": bot_state.balance,
        "coinValue": coin_value,
        "initialBalance": initial_balance,
        "totalPnl": total_pnl,
        "totalPnlPct": total_pnl_pct,
        "heldBtc": bot_state.held_btc,
        "avgBuyPrice": bot_state.avg_buy_price,
        "entryKrw": bot_state.entry_krw,
        "positionPnl": position_pnl,
        "positionPnlPct": position_pnl_pct,
        "positions": positions,
        "currentYield": current_yield,
        "yieldBasis": "net_after_fees",
        "feeRate": bot_state.fee_rate,
        "entryCostKrw": bot_state.entry_cost_krw,
        "targetYield": bot_state.target_yield,
        "exitMode": bot_state.exit_mode,
        "trailingStartYield": bot_state.trailing_start_yield,
        "trailingDropPct": bot_state.trailing_drop_pct,
        "peakYield": bot_state.peak_yield,
        "investmentMode": bot_state.investment_mode,
        "entryMode": bot_state.entry_mode,
        "entrySlices": bot_state.entry_slices,
        "entryCount": bot_state.entry_count,
        "plannedTotalKrw": bot_state.planned_total_krw,
        "addEntryDropPct": bot_state.add_entry_drop_pct,
        "autoRestartAfterProfit": bot_state.auto_restart_after_profit,
        "rotateExistingAccepted": bot_state.rotate_existing_accepted,
        "targetPrice": target_price,
        "stopLossYield": bot_state.stop_loss_yield,
        "profitProtectionYield": protection_yield,
        "profitProtectStartYield": bot_state.profit_protect_start_yield,
        "breakevenProtectYield": bot_state.breakeven_protect_yield,
        "stopPrice": stop_price,
        "lastOrderUuid": bot_state.last_order_uuid,
        "lastOrderSide": bot_state.last_order_side,
        "lastOrderStatus": bot_state.last_order_status,
        "decisionNote": bot_state.decision_note,
        "marketGuardNote": bot_state.market_guard_note,
        "cooldownCount": len(bot_state.cooldowns),
        "entryRule": bot_state.entry_rule,
        "entryPolicyVersion": ENTRY_POLICY_VERSION,
        "exitRule": bot_state.exit_rule,
        "riskRule": bot_state.risk_rule,
        "currentScore": bot_state.current_score,
        "pollIntervalSeconds": 2,
        "logs": bot_state.logs[-20:],
    }

@router.get("/performance")
async def performance(mode: str = "all", Authorization: str = Header(None), db: Session = Depends(get_db)):
    """전략 성적표: 수수료 차감 후 승률, 기대값, 손익비, 최대 낙폭."""
    user_id = None
    if Authorization and Authorization.replace("Bearer ", "").strip():
        user_id = get_current_user(Authorization.replace("Bearer ", ""), db).id
    query = db.query(TradeRecord)
    query = query.filter(TradeRecord.user_id == user_id) if user_id is not None else query.filter(TradeRecord.user_id.is_(None))
    if mode == "practice":
        query = query.filter(TradeRecord.mode == "practice")
    elif mode == "real":
        query = query.filter(TradeRecord.mode.in_(["real", "bithumb_real"]))
    rows = query.order_by(TradeRecord.id.asc()).limit(5000).all()
    trades = [{"pnl_krw": r.pnl_krw, "pnl_pct": r.pnl_pct} for r in rows]
    result = compute_performance(trades)
    result["mode"] = mode
    result["feeRate"] = bot_state.fee_rate
    result["recentTrades"] = [
        {
            "ticker": r.ticker,
            "mode": r.mode,
            "pnlKrw": r.pnl_krw,
            "pnlPct": r.pnl_pct,
            "reason": r.reason,
            "time": r.created_at.isoformat() if r.created_at else None,
        }
        for r in rows[-10:][::-1]
    ]
    return result


@router.get('/analysis-report')
async def analysis_report(Authorization: str = Header(None), db: Session = Depends(get_db)):
    """Explicit user-owned export. Never includes keys, sessions, raw logs or other accounts."""
    if not Authorization or not Authorization.startswith('Bearer '):
        raise HTTPException(401, '분석 자료를 받으려면 로그인하세요.')
    user = get_current_user(Authorization[7:], db)
    # performance applies this authenticated user's ID to every database query.
    report = await performance(mode='real', Authorization=Authorization, db=db)
    return JSONResponse({
        'schemaVersion': 1,
        'scope': '본인 계정의 완료된 실거래, 최대 5000건 및 최근 10건 상세',
        'performance': report,
        'limitations': ['미실현 손익과 미체결 주문은 포함하지 않습니다.',
                         '현재 화면의 추정 수수료율과 과거 체결 수수료는 다를 수 있습니다.',
                         '이 자료만으로 전략 변경 후 수익을 보장하거나 비교할 수 없습니다.'],
    }, headers={'Cache-Control': 'no-store',
                'Content-Disposition': 'attachment; filename="zenthex-trading-report.json"'})

# Recovery never places an order. Protection starts only on a separate owner action.
class RecoveryConfig(UpbitKeyCheck):
    model_config = ConfigDict(allow_inf_nan=False)
    expectedQuantity: float | None = Field(default=None, gt=0)
    inspectionId: str = ''
    accepted: bool = False

class RecoveryProtection(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    trailingStartYield: float = Field(gt=1, le=1.5)
    trailingDropPct: float = Field(ge=0.0015, le=0.05)
    stopLossYield: float = Field(ge=0.5, lt=1)
    accepted: bool = False


def recovery_owner(authorization, db):
    user = require_trading_permission(authorization, db)
    if user.role != 'owner' or not getattr(user, 'is_active', False) or getattr(user, 'approval_status', None) != 'approved':
        raise HTTPException(403, '승인된 활성 대표 계정만 주문 복구를 할 수 있습니다.')
    if ENGINE_TASK is not None and not ENGINE_TASK.done():
        raise HTTPException(409, '엔진 실행 중입니다. 주문 기록을 바꾸지 않습니다.')
    if bot_state.state not in {TradingState.ERROR, TradingState.STOPPED}:
        raise HTTPException(409, '엔진 정지 상태에서만 복구할 수 있습니다.')
    if bot_state.owner_user_id not in {None, user.id}:
        raise HTTPException(403, '다른 사용자의 엔진입니다.')
    return user


async def recovery_snapshot(config, user):
    from trading.recovery import reconcile
    access, secret = clean_api_key(config.accessKey), clean_api_key(config.secretKey)
    if not access or not secret:
        raise HTTPException(400, '조회 전용 대조를 위해 기존 업비트 키를 입력하세요. 키는 저장하지 않습니다.')
    client = UpbitClient(access, secret)
    try:
        snapshot, guard = await reconcile(client, user.id)
    except PermissionError:
        raise HTTPException(403, '저장 주문의 대표 계정과 다릅니다.')
    except (ValueError, RuntimeError) as error:
        raise HTTPException(409, str(error))
    except Exception:
        raise HTTPException(502, '거래소 조회에 실패했습니다. 주문 기록과 엔진을 변경하지 않았습니다.')
    if config.expectedQuantity is not None and not math.isclose(snapshot['quantity'], config.expectedQuantity, rel_tol=0, abs_tol=1e-8):
        raise HTTPException(409, '입력한 보유 수량과 확정 체결 수량이 다릅니다.')
    return snapshot, guard, client


@router.post('/recovery/inspect')
async def inspect_recovery(config: RecoveryConfig, Authorization: str = Header(None), db: Session = Depends(get_db)):
    async with ENGINE_CONTROL_LOCK:
        user = recovery_owner(Authorization, db)
        snapshot, _, _ = await recovery_snapshot(config, user)
        return JSONResponse({'status': 'success', **snapshot, 'ordersSubmitted': False}, headers={'Cache-Control': 'no-store'})


@router.post('/recovery/restore')
async def restore_recovery(config: RecoveryConfig, Authorization: str = Header(None), db: Session = Depends(get_db)):
    from trading.recovery import read_guard
    from trading.orders import guard_path, save_guard
    import shutil, time
    async with ENGINE_CONTROL_LOCK:
        user = recovery_owner(Authorization, db)
        if not config.accepted or not config.inspectionId:
            raise HTTPException(400, '체결 조회 결과 확인과 복구 동의가 필요합니다.')
        snapshot, guard, client = await recovery_snapshot(config, user)
        if config.inspectionId != snapshot['inspectionId']:
            raise HTTPException(409, '조회 이후 기록이 바뀌었습니다. 다시 조회하세요.')
        if bot_state.held_btc > 0 and (bot_state.active_ticker != snapshot['ticker'] or not math.isclose(bot_state.held_btc, snapshot['quantity'], rel_tol=0, abs_tol=1e-8)):
            raise HTTPException(409, '기존 엔진 보유 수량과 다릅니다.')
        # All exchange reads have completed. No await until the paused state is restored.
        _, digest = read_guard()
        if digest != snapshot['inspectionId']:
            raise HTTPException(409, '복구 기록이 바뀌었습니다.')
        path = guard_path()
        backup = path.with_name('recovery-backup-' + str(time.time_ns()) + '.json')
        shutil.copy2(path, backup)
        os.chmod(backup, 0o600)
        save_guard('holding', ticker=snapshot['ticker'], owner_user_id=user.id,
                   order_uuid=guard['order_uuid'], quantity=snapshot['quantity'],
                   entry_cost=snapshot['entryCost'], prior_quantity=0, recovered=True)
        b = bot_state
        b.upbit = client
        b.owner_user_id = user.id
        b.trading_mode = 'real'
        b.exchange = 'upbit'
        b.is_real_key = True
        b.active_ticker = b.selected_ticker = snapshot['ticker']
        b.balance = snapshot['cashBalance']
        b.held_btc = snapshot['quantity']
        b.avg_buy_price = snapshot['averagePrice']
        b.entry_krw = snapshot['funds']
        b.entry_cost_krw = snapshot['entryCost']
        b.fee_rate = exchange_fee_rate('upbit')
        b.entry_count = b.entry_slices = 1
        b.entry_mode = 'single'
        b.auto_restart_after_profit = False
        b.recovery_manage_only = True
        b.peak_yield = 1.0
        b.last_order_uuid = guard['order_uuid']
        b.last_order_side = 'BUY'
        b.last_order_status = snapshot['orderState']
        b.state = TradingState.STOPPED
        b.decision_note = '실제 체결·가용 잔고를 대조해 보유분을 복구했습니다. 자동 보호는 별도 시작이 필요합니다. 과거 최고가는 알 수 없습니다.'
        log_trade('[Recovery] 체결·잔고 대조 완료. 보유분만 복구하고 정지 유지. 주문 없음.')
        return JSONResponse({'status': 'success', **snapshot, 'state': b.state, 'ordersSubmitted': False}, headers={'Cache-Control': 'no-store'})


@router.post('/recovery/protect')
async def protect_recovery(config: RecoveryProtection, Authorization: str = Header(None), db: Session = Depends(get_db)):
    global ENGINE_TASK
    from trading.recovery import reconcile
    from trading.engine import executable_exit_price
    async with ENGINE_CONTROL_LOCK:
        user = recovery_owner(Authorization, db)
        if not config.accepted or not bot_state.recovery_manage_only or not bot_state.upbit:
            raise HTTPException(409, '보유분 복구와 자동 매도 동의가 먼저 필요합니다.')
        if os.getenv('ZENTHEX_ENABLE_LIVE_TRADING', 'false').lower() != 'true' or admin_kill_switch():
            raise HTTPException(409, '실거래 잠금 또는 긴급 정지 상태입니다.')
        if config.trailingDropPct >= config.trailingStartYield - 1:
            raise HTTPException(400, '추적 하락폭은 시작 수익률보다 작아야 합니다.')
        try:
            snapshot, _ = await reconcile(bot_state.upbit, user.id)
        except Exception:
            raise HTTPException(409, '체결·잔고를 다시 대조하지 못했습니다. 보호를 시작하지 않았습니다.')
        if not math.isclose(snapshot['quantity'], bot_state.held_btc, rel_tol=0, abs_tol=1e-8):
            raise HTTPException(409, '복구 후 보유 수량이 바뀌었습니다.')
        price = await asyncio.to_thread(executable_exit_price, snapshot['ticker'], snapshot['quantity'])
        if price <= 0 or admin_kill_switch():
            raise HTTPException(409, '현재 매도 호가 또는 긴급 정지 상태를 확인하세요.')
        bot_state.exit_mode = 'trailing'
        bot_state.trailing_start_yield = config.trailingStartYield
        bot_state.trailing_drop_pct = config.trailingDropPct
        bot_state.stop_loss_yield = config.stopLossYield
        bot_state.peak_yield = max(1.0, net_yield(price))
        bot_state.auto_restart_after_profit = False
        bot_state.state = TradingState.HOLDING
        bot_state.decision_note = '복구한 보유분만 추적 익절 감시 중입니다. 신규 매수·자동 재진입 없음. 최고가는 보호 재개 시점부터 측정합니다.'
        ENGINE_TASK = asyncio.create_task(scalping_loop())
        return JSONResponse({'status': 'success', 'state': 'HOLDING', 'manageOnly': True, 'peakFromResume': True}, headers={'Cache-Control': 'no-store'})


def admin_kill_switch():
    from admin.router import admin_state
    return bool(admin_state.global_kill_switch)


async def flat_recovery_snapshot(config, user):
    from trading.recovery import reconcile_flat
    access, secret = clean_api_key(config.accessKey), clean_api_key(config.secretKey)
    if not access or not secret:
        raise HTTPException(400, '기존 업비트 키로 실제 주문과 잔고를 조회해야 합니다.')
    if bot_state.held_btc != 0 or bot_state.avg_buy_price != 0:
        raise HTTPException(409, '엔진에 보유분이 있어 외부 정리 기록을 확정할 수 없습니다.')
    try:
        return await reconcile_flat(UpbitClient(access, secret), user.id)
    except PermissionError:
        raise HTTPException(403, '저장 주문의 대표 계정과 다릅니다.')
    except (ValueError, RuntimeError) as error:
        raise HTTPException(409, str(error))
    except Exception:
        raise HTTPException(502, '거래소 대조 실패. 복구 기록을 변경하지 않았습니다.')


@router.post('/recovery/flat/inspect')
async def inspect_flat_recovery(config: RecoveryConfig, Authorization: str = Header(None), db: Session = Depends(get_db)):
    async with ENGINE_CONTROL_LOCK:
        user = recovery_owner(Authorization, db)
        snapshot, _ = await flat_recovery_snapshot(config, user)
        return JSONResponse({'status':'success', **snapshot}, headers={'Cache-Control':'no-store'})


@router.post('/recovery/flat/close')
async def close_flat_recovery(config: RecoveryConfig, Authorization: str = Header(None), db: Session = Depends(get_db)):
    from trading.recovery import read_guard
    from trading.orders import guard_path
    import time
    async with ENGINE_CONTROL_LOCK:
        user = recovery_owner(Authorization, db)
        if not config.accepted or not config.inspectionId:
            raise HTTPException(400, '잔고 대조 결과 확인과 외부 정리 동의가 필요합니다.')
        snapshot, guard = await flat_recovery_snapshot(config, user)
        if snapshot['inspectionId'] != config.inspectionId:
            raise HTTPException(409, '조회 후 주문 기록이 바뀌었습니다.')
        _, digest = read_guard()
        if digest != config.inspectionId:
            raise HTTPException(409, '주문 기록이 바뀌었습니다.')
        path = guard_path()
        if path.is_symlink():
            raise HTTPException(409, '복구 기록 경로를 확인해야 합니다.')
        # Archive by atomic rename. A failed archive never clears the active guard.
        archive = path.with_name('external-flat-' + str(time.time_ns()) + '.json')
        os.rename(path, archive)
        bot_state.upbit = None
        bot_state.is_real_key = False
        bot_state.recovery_manage_only = False
        bot_state.owner_user_id = None
        bot_state.trading_mode = 'practice'
        bot_state.exchange = 'upbit'
        bot_state.balance = snapshot['cashBalance']
        bot_state.state = TradingState.STOPPED
        bot_state.decision_note = '외부 정리 후 보유 0·미체결 없음을 대조했습니다. 엔진은 정지 상태이며 새 시작은 별도 요청해야 합니다.'
        log_trade('[Recovery] 외부 정리 대조 완료. 원본 기록 보관, 엔진 정지 유지. 자동매매 성적 집계 없음.')
        return JSONResponse({'status':'success', **snapshot, 'state':'STOPPED',
            'message':bot_state.decision_note}, headers={'Cache-Control':'no-store'})
