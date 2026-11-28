import json
import os
import re
from datetime import datetime, timezone
import requests

# ==========================================
# 1. USDC 資金與鏈上轉帳設定（可依實際路徑修改）
# ==========================================
STARTING_USDC_BUDGET = 100.0  # 你準備投入的 USDC 總額

# 選擇你的 USDC 入金路徑：
# "polygon_wallet"   -> 自有錢包 (如 MetaMask) 已有 Polygon USDC，直接轉入 Polymarket（最省）
# "exchange_polygon" -> 從交易所 (如 Binance/OKX/Coinbase) 提領 Polygon USDC，經自有錢包轉入
# "cross_chain_l2"   -> 從 Base / Arbitrum / Optimism / Solana 等其他鏈轉入（含些微橋接點差）
USDC_ROUTE_PRESET = "polygon_wallet"

USDC_ROUTES = {
    "polygon_wallet": {
        "name": "自有錢包直轉 Polygon USDC",
        "deposit_fixed_fee": 0.02,   # Polygon 鏈上轉帳 Gas 約 $0.02
        "deposit_spread_rate": 0.0,  # 同鏈直轉無兌換點差
        "withdraw_fixed_fee": 0.02,  # 日後提領回自有錢包 Gas 約 $0.02
        "withdraw_spread_rate": 0.0,
    },
    "exchange_polygon": {
        "name": "交易所提幣 Polygon USDC（經自有錢包中轉）",
        "deposit_fixed_fee": 0.82,   # 交易所提幣費 ~$0.80 + 錢包轉帳 Gas ~$0.02
        "deposit_spread_rate": 0.0,
        "withdraw_fixed_fee": 0.05,  # 提回錢包再轉回交易所 Gas
        "withdraw_spread_rate": 0.0,
    },
    "cross_chain_l2": {
        "name": "其他 L2 / Solana 跨鏈轉入 USDC",
        "deposit_fixed_fee": 0.15,   # 跨鏈 Gas 費
        "deposit_spread_rate": 0.001, # 約 0.1% 跨鏈 / 兌換點差
        "withdraw_fixed_fee": 0.15,
        "withdraw_spread_rate": 0.001,
    },
}

ROUTE_CFG = USDC_ROUTES[USDC_ROUTE_PRESET]

# ==========================================
# 2. 交易策略與真實盤口風控參數
# ==========================================
TRADE_BUDGET_PER_ORDER = 20.0  # 每次下單預算（USDC，含買入手續費）
MIN_PRICE = 0.20               # 只買賣一價落在 20¢ ~ 80¢ 的盤口
MAX_PRICE = 0.80
TARGET_MIN_P = 0.55            # 示範篩選區間：偏好機率 55% ~ 78% 的選項
TARGET_MAX_P = 0.78
MAX_SPREAD = 0.03              # 價差保護：買一與賣一價差超過 3¢ 不進場
MIN_24H_VOL = 10000.0          # 只看 24 小時成交量 >= $10,000 的流動性市場
EXCLUDE_SPORTS = True          # 嚴格排除所有體育與電競盤
MAX_POSITIONS = 4              # 最多同時持有市場數
DEFAULT_FEE_RATE = 0.05        # 若 API 未提供費率時的保守預設值
STATE_FILE = "pm_sim_state_v4_usdc.json"

GAMMA_EVENTS_API = "https://gamma-api.polymarket.com/events"
CLOB_BOOK_API = "https://clob.polymarket.com/book"

SPORTS_TAGS = {
    "sports", "sport", "nba", "nfl", "mlb", "nhl", "wnba", "ncaa", "mls",
    "soccer", "football", "basketball", "baseball", "hockey", "tennis",
    "golf", "pga", "ufc", "mma", "boxing", "f1", "formula-1", "motorsport",
    "nascar", "cricket", "rugby", "esports", "olympics", "world-cup", "fifa",
    "premier-league", "champions-league", "la-liga", "serie-a", "bundesliga",
    "ligue-1", "atp", "wta", "badminton", "volleyball", "snooker", "darts",
}

SPORTS_REGEX = re.compile(
    r"\b(nba|nfl|mlb|nhl|wnba|ncaa|ufc|mma|fifa|epl|atp|wta|pga|f1|nascar|"
    r"soccer|football|basketball|baseball|hockey|tennis|cricket|rugby|esports|"
    r"premier league|champions league|la liga|serie a|bundesliga|super bowl|"
    r"world series|stanley cup|world cup|grand prix|moneyline|over/under|"
    r"o/u|spread:|counter-strike|cs2|valorant|league of legends|dota 2)\b",
    re.IGNORECASE,
)

# ==========================================
# 3. USDC 鏈上轉帳耗損計算模組
# ==========================================
def calculate_usdc_deposit(usdc_budget, cfg):
    fixed_fee = cfg["deposit_fixed_fee"]
    after_fixed = max(0.0, usdc_budget - fixed_fee)
    spread_cost = after_fixed * cfg["deposit_spread_rate"]
    net_usdc = max(0.0, after_fixed - spread_cost)
    total_loss = usdc_budget - net_usdc

    return {
        "route_name": cfg["name"],
        "initial_usdc": round(usdc_budget, 4),
        "fixed_fee": round(fixed_fee, 4),
        "spread_cost": round(spread_cost, 4),
        "total_deposit_loss": round(total_loss, 4),
        "loss_pct": round((total_loss / usdc_budget) * 100, 3) if usdc_budget > 0 else 0.0,
        "starting_balance": round(net_usdc, 4),
    }

def calculate_usdc_withdraw(current_usdc, cfg):
    if current_usdc <= 0:
        return 0.0, 0.0
    spread_cost = current_usdc * cfg["withdraw_spread_rate"]
    total_exit_cost = spread_cost + cfg["withdraw_fixed_fee"]
    net_back = max(0.0, current_usdc - total_exit_cost)
    return round(net_back, 4), round(total_exit_cost, 4)

def calculate_breakeven_balance(initial_usdc, cfg):
    rate = cfg["withdraw_spread_rate"]
    fixed = cfg["withdraw_fixed_fee"]
    return round((initial_usdc + fixed) / (1.0 - rate), 4)

# ==========================================
# 4. 投資組合狀態管理
# ==========================================
def load_portfolio():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)

    deposit_info = calculate_usdc_deposit(STARTING_USDC_BUDGET, ROUTE_CFG)
    return {
        "deposit": deposit_info,
        "route_cfg": ROUTE_CFG,
        "initial_usdc": deposit_info["initial_usdc"],
        "starting_balance": deposit_info["starting_balance"],
        "cash": deposit_info["starting_balance"],
        "total_trading_fees_paid": 0.0,
        "total_slippage_cost": 0.0,
        "positions": {},
        "history": [],
    }

def save_portfolio(portfolio):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(portfolio, f, indent=2, ensure_ascii=False)

# ==========================================
# 5. Polymarket 官方動態費率與真實訂單簿模擬
# ==========================================
def calc_taker_fee(shares, price, fee_rate, exponent=1.0):
    """官方公式: fee = C * feeRate * (p * (1 - p))^exponent，小數第 5 位四捨五入"""
    if fee_rate <= 0 or shares <= 0 or not (0.0 < price < 1.0):
        return 0.0
    fee = shares * fee_rate * ((price * (1.0 - price)) ** exponent)
    return round(fee, 5) if fee >= 0.00001 else 0.0

def get_orderbook(token_id):
    try:
        res = requests.get(CLOB_BOOK_API, params={"token_id": token_id}, timeout=8)
        res.raise_for_status()
        book = res.json()
        asks = sorted(
            [(float(a["price"]), float(a["size"])) for a in book.get("asks", []) if float(a["size"]) > 0],
            key=lambda x: x[0],
        )
        bids = sorted(
            [(float(b["price"]), float(b["size"])) for b in book.get("bids", []) if float(b["size"]) > 0],
            key=lambda x: x[0],
            reverse=True,
        )
        return bids, asks
    except Exception:
        return [], []

def simulate_market_buy(asks, budget_usdc, fee_rate, fee_exp=1.0):
    """真實吃單買入：沿賣盤由低往上掃，並扣除該市場真實動態 Taker Fee"""
    if not asks:
        return None

    best_ask = asks[0][0]
    remaining = budget_usdc
    total_shares = 0.0
    total_notional = 0.0
    total_fee = 0.0

    for price, avail_size in asks:
        if remaining <= 0.01:
            break
        unit_fee = fee_rate * ((price * (1.0 - price)) ** fee_exp) if fee_rate > 0 else 0.0
        unit_total_cost = price + unit_fee
        take_shares = min(avail_size, remaining / unit_total_cost)
        if take_shares <= 0:
            break

        notional = take_shares * price
        fee = calc_taker_fee(take_shares, price, fee_rate, fee_exp)

        total_shares += take_shares
        total_notional += notional
        total_fee += fee
        remaining -= (notional + fee)

    if total_shares <= 0 or (total_notional + total_fee) < budget_usdc * 0.95:
        return None

    avg_price = total_notional / total_shares
    slippage_cost = max(0.0, (avg_price - best_ask) * total_shares)

    return {
        "shares": total_shares,
        "best_ask": best_ask,
        "avg_price": avg_price,
        "notional": total_notional,
        "fee": total_fee,
        "total_spent": total_notional + total_fee,
        "slippage_cost": slippage_cost,
        "slippage_pct": ((avg_price - best_ask) / best_ask * 100) if best_ask > 0 else 0.0,
    }

def simulate_market_sell(bids, shares_to_sell, fee_rate, fee_exp=1.0):
    """計算此刻市價平倉賣出，扣滑點與賣出費後的實際到手 USDC"""
    if not bids or shares_to_sell <= 0:
        return 0.0, 0.0

    remaining = shares_to_sell
    net_proceeds = 0.0
    total_fee = 0.0

    for price, avail_size in bids:
        if remaining <= 1e-6:
            break
        take = min(avail_size, remaining)
        gross = take * price
        fee = calc_taker_fee(take, price, fee_rate, fee_exp)
        net_proceeds += (gross - fee)
        total_fee += fee
        remaining -= take

    return net_proceeds, total_fee

# ==========================================
# 6. 非體育市場抓取與費率解析
# ==========================================
def safe_parse_list(value):
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        try:
            return json.loads(value)
        except Exception:
            return []
    return []

def is_sports_event_or_market(event, market):
    for tag in event.get("tags") or []:
        slug = str(tag.get("slug") or "").lower()
        label = str(tag.get("label") or "").lower()
        if slug in SPORTS_TAGS or label in SPORTS_TAGS or "sport" in slug:
            return True

    category = str(event.get("category") or market.get("category") or "").lower()
    if "sport" in category or category in SPORTS_TAGS:
        return True

    if market.get("sportsMarketType") or market.get("gameId") or event.get("gameId"):
        return True

    text = f"{event.get('title', '')} {event.get('slug', '')} {market.get('question', '')}"
    return bool(SPORTS_REGEX.search(text))

def fetch_non_sports_markets(limit=60):
    params = {
        "active": "true",
        "closed": "false",
        "limit": limit,
        "order": "volume24hr",
        "ascending": "false",
    }
    res = requests.get(GAMMA_EVENTS_API, params=params, timeout=12)
    res.raise_for_status()
    events = res.json()

    candidates = []
    for ev in events:
        tags = [str(t.get("label") or "") for t in (ev.get("tags") or []) if t.get("label")]
        for m in ev.get("markets") or []:
            if not m.get("active", True) or m.get("closed", False):
                continue
            if not m.get("acceptingOrders", True) or not m.get("enableOrderBook", True):
                continue
            if EXCLUDE_SPORTS and is_sports_event_or_market(ev, m):
                continue

            vol24 = float(m.get("volume24hr") or 0.0)
            if vol24 < MIN_24H_VOL:
                continue

            outcomes = safe_parse_list(m.get("outcomes"))
            prices = safe_parse_list(m.get("outcomePrices"))
            token_ids = safe_parse_list(m.get("clobTokenIds"))
            if not (outcomes and prices and token_ids) or len(outcomes) != len(token_ids):
                continue

            fees_enabled = m.get("feesEnabled")
            fee_schedule = m.get("feeSchedule") or {}
            if fees_enabled is False:
                fee_rate, fee_exp = 0.0, 1.0
            elif isinstance(fee_schedule, dict) and fee_schedule.get("rate") is not None:
                fee_rate = float(fee_schedule.get("rate", 0.0))
                fee_exp = float(fee_schedule.get("exponent", 1.0))
            else:
                fee_rate, fee_exp = DEFAULT_FEE_RATE, 1.0

            candidates.append({
                "id": str(m.get("id")),
                "question": m.get("question", "Unknown Market"),
                "tags": ", ".join(tags[:3]) if tags else "General",
                "vol24": vol24,
                "outcomes": outcomes,
                "prices": prices,
                "token_ids": token_ids,
                "fee_rate": fee_rate,
                "fee_exp": fee_exp,
            })

    candidates.sort(key=lambda x: x["vol24"], reverse=True)
    return candidates

# ==========================================
# 7. 下單與結算估值流程
# ==========================================
def execute_real_buy(portfolio, market, idx, outcome_name, token_id):
    if portfolio["cash"] < 2.0:
        return False

    bids, asks = get_orderbook(token_id)
    if not bids or not asks:
        return False

    best_bid, best_ask = bids[0][0], asks[0][0]
    spread = best_ask - best_bid

    if spread > MAX_SPREAD or not (MIN_PRICE <= best_ask <= MAX_PRICE):
        return False

    budget = min(TRADE_BUDGET_PER_ORDER, portfolio["cash"])
    sim = simulate_market_buy(asks, budget, market["fee_rate"], market["fee_exp"])
    if not sim:
        return False

    portfolio["cash"] -= sim["total_spent"]
    portfolio["total_trading_fees_paid"] += sim["fee"]
    portfolio["total_slippage_cost"] += sim["slippage_cost"]

    pos_key = f"{market['id']}_{idx}"
    portfolio["positions"][pos_key] = {
        "market_id": market["id"],
        "question": market["question"],
        "tags": market["tags"],
        "outcome": outcome_name,
        "token_id": token_id,
        "fee_rate": market["fee_rate"],
        "fee_exp": market["fee_exp"],
        "shares": sim["shares"],
        "avg_price": sim["avg_price"],
        "fees_paid": sim["fee"],
        "total_cost": sim["total_spent"],
        "entry_time": datetime.now(timezone.utc).isoformat(),
    }

    portfolio["history"].append({
        "time": datetime.now(timezone.utc).isoformat(),
        "action": "BUY",
        "question": market["question"],
        "outcome": outcome_name,
        "fee_rate": market["fee_rate"],
        "best_ask": sim["best_ask"],
        "avg_price": round(sim["avg_price"], 4),
        "fee_paid": round(sim["fee"], 5),
        "shares": round(sim["shares"], 2),
        "total_cost": round(sim["total_spent"], 2),
    })

    print(
        f"✅ [買入成交] {market['question'][:42]} ({outcome_name})\n"
        f"   標籤: [{market['tags']}] | 市場費率: {market['fee_rate']} | 價差: {spread*100:.1f}¢\n"
        f"   賣一價: ${sim['best_ask']:.3f} -> 實際均價: ${sim['avg_price']:.4f} "
        f"(滑點 {sim['slippage_pct']:.2f}%) | 交易費: ${sim['fee']:.4f} | 實付: ${sim['total_spent']:.2f}"
    )
    return True

def resolve_and_mark_to_market(portfolio):
    total_liq_value = 0.0
    to_remove = []

    if portfolio["positions"]:
        print("\n🔍 正在讀取持倉最新訂單簿與即時變現價值...")

    for key, pos in portfolio["positions"].items():
        bids, asks = get_orderbook(pos["token_id"])
        best_bid = bids[0][0] if bids else 0.0
        best_ask = asks[0][0] if asks else 1.0
        mid_price = (best_bid + best_ask) / 2.0

        # 結算贖回免手續費
        if mid_price >= 0.99 or best_bid >= 0.99:
            payout = pos["shares"] * 1.0
            portfolio["cash"] += payout
            portfolio["history"].append({
                "time": datetime.now(timezone.utc).isoformat(),
                "action": "SETTLE_WIN",
                "question": pos["question"],
                "payout": round(payout, 2),
            })
            print(f"🏆 [事件結算獲勝] {pos['question'][:40]} -> 贖回 +${payout:.2f} USDC")
            to_remove.append(key)
        elif mid_price <= 0.01 and best_ask <= 0.02:
            portfolio["history"].append({
                "time": datetime.now(timezone.utc).isoformat(),
                "action": "SETTLE_LOSS",
                "question": pos["question"],
                "payout": 0.0,
            })
            print(f"💀 [事件結算歸零] {pos['question'][:40]} -> 本金歸零")
            to_remove.append(key)
        else:
            liq_value, est_sell_fee = simulate_market_sell(
                bids, pos["shares"], pos.get("fee_rate", DEFAULT_FEE_RATE), pos.get("fee_exp", 1.0)
            )
            pos["best_bid"] = best_bid
            pos["liq_value"] = liq_value
            pos["est_sell_fee"] = est_sell_fee
            total_liq_value += liq_value

    for k in to_remove:
        del portfolio["positions"][k]

    return total_liq_value

# ==========================================
# 8. USDC 儀表板
# ==========================================
def print_dashboard(portfolio, positions_liq_value):
    dep = portfolio["deposit"]
    cfg = portfolio["route_cfg"]

    initial_usdc = portfolio["initial_usdc"]
    starting_balance = portfolio["starting_balance"]
    total_equity = portfolio["cash"] + positions_liq_value

    onchain_pnl = total_equity - starting_balance
    onchain_roi = (onchain_pnl / starting_balance * 100) if starting_balance > 0 else 0.0

    est_back_usdc, est_withdraw_cost = calculate_usdc_withdraw(total_equity, cfg)
    true_net_pnl = est_back_usdc - initial_usdc
    true_net_roi = (true_net_pnl / initial_usdc * 100) if initial_usdc > 0 else 0.0

    breakeven = calculate_breakeven_balance(initial_usdc, cfg)
    needed_roi = ((breakeven - starting_balance) / starting_balance * 100) if starting_balance > 0 else 0.0

    print("\n" + "=" * 68)
    print(f"🪙 USDC 鏈上入金報告 [{dep['route_name']}]")
    print("=" * 68)
    print(f"投入 USDC 總本金     : {initial_usdc:.2f} USDC")
    print(f"  ├─ 鏈上/提幣固定費 : -{dep['fixed_fee']:.4f} USDC")
    print(f"  └─ 跨鏈/兌換點差   : -{dep['spread_cost']:.4f} USDC")
    print(f"實際到帳餘額         : {starting_balance:.4f} USDC (開局耗損 -{dep['loss_pct']:.3f}%)")
    print(f"完整進出回本門檻     : 達 {breakeven:.4f} USDC (場內只需賺 +{needed_roi:.3f}% 即打平)")

    print("\n" + "=" * 68)
    print(f"📊 Polymarket 真實模擬器 v4.0 (純 USDC 版 | {datetime.now().strftime('%Y-%m-%d %H:%M:%S')})")
    print("=" * 68)
    print(f"可用現金 (USDC)      : ${portfolio['cash']:.2f}")
    print(f"持倉即時變現價值     : ${positions_liq_value:.2f} (已預扣市價砸盤滑點＋賣出費)")
    print(f"場內總資產           : ${total_equity:.2f}")
    print(f"場內純交易損益       : ${onchain_pnl:+.2f} ({onchain_roi:+.2f}%)")
    print(f"  ├─ 累計交易手續費  : -${portfolio['total_trading_fees_paid']:.4f}")
    print(f"  └─ 累計買入滑點    : -${portfolio['total_slippage_cost']:.4f}")
    print("-" * 68)
    print(f"💼 若此刻提回錢包    : ${est_back_usdc:.2f} USDC (扣除提領耗損 -${est_withdraw_cost:.4f})")
    print(f"💰 總計真實淨損益    : ${true_net_pnl:+.2f} USDC ({true_net_roi:+.2f}%)")
    print("-" * 68)

    if not portfolio["positions"]:
        print("目前無持倉。")
    else:
        print(f"📦 當前持倉 ({len(portfolio['positions'])} 筆):")
        for pos in portfolio["positions"].values():
            cost_basis = pos["total_cost"]
            liq_val = pos.get("liq_value", 0.0)
            u_pnl = liq_val - cost_basis
            u_roi = (u_pnl / cost_basis * 100) if cost_basis > 0 else 0.0
            print(f"  • [{pos['outcome']}] {pos['question'][:44]} (feeRate={pos.get('fee_rate')})")
            print(f"    股數: {pos['shares']:.1f} | 均價: ${pos['avg_price']:.4f} | 買一價: ${pos.get('best_bid', 0):.3f} | 即時淨損益: ${u_pnl:+.2f} ({u_roi:+.1f}%)")
    print("=" * 68)

# ==========================================
# 9. 主執行流程
# ==========================================
def run_simulation_cycle():
    portfolio = load_portfolio()
    positions_liq_value = resolve_and_mark_to_market(portfolio)

    if portfolio["cash"] >= 5.0 and len(portfolio["positions"]) < MAX_POSITIONS:
        print("\n🔎 掃描高流動性非體育市場（讀取真實訂單簿與各市場 feeSchedule）...")
        markets = fetch_non_sports_markets(limit=60)

        for m in markets:
            if len(portfolio["positions"]) >= MAX_POSITIONS or portfolio["cash"] < 5.0:
                break

            for idx, (out_name, p_str, tid) in enumerate(zip(m["outcomes"], m["prices"], m["token_ids"])):
                try:
                    p = float(p_str)
                except ValueError:
                    continue

                pos_key = f"{m['id']}_{idx}"
                if pos_key in portfolio["positions"]:
                    continue

                if TARGET_MIN_P <= p <= TARGET_MAX_P:
                    if execute_real_buy(portfolio, m, idx, out_name, tid):
                        break

        positions_liq_value = sum(
            simulate_market_sell(
                get_orderbook(pos["token_id"])[0],
                pos["shares"],
                pos.get("fee_rate", DEFAULT_FEE_RATE),
                pos.get("fee_exp", 1.0),
            )[0]
            for pos in portfolio["positions"].values()
        )

    save_portfolio(portfolio)
    print_dashboard(portfolio, positions_liq_value)

if __name__ == "__main__":
    run_simulation_cycle()
