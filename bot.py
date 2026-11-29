import json
import os
import time
from datetime import datetime, timezone
import requests

STATE_FILE = "pm_sim_state_v4_usdc.json"
GAMMA_API = "https://gamma-api.polymarket.com/markets"
CLOB_BOOK_API = "https://clob.polymarket.com/book"

# === v5.0 保守型策略參數 ===
INITIAL_CAPITAL = 100.0
ORDER_SIZE_USDC = 10.0        # 單筆僅投入 $10，分散風險
MAX_POSITIONS = 6             # 最多同時持有/掛單 6 筆
MIN_CASH_BUFFER = 15.0        # 永遠保留至少 $15 現金緩衝
MIN_PROB = 0.82               # 只挑隱含勝率 >= 82% 的高確定性方
MAX_PROB = 0.95               # 不買 > 95% 利潤空間過小的極端尾盤
MAX_SPREAD = 0.02             # 買賣價差超過 $0.02 的盤口直接過濾
MIN_LIQUIDITY = 10000.0       # 盤口流動性至少 $10,000
MIN_VOLUME_24H = 5000.0       # 24 小時成交量至少 $5,000
MAX_HOURS_TO_END = 168.0      # 只做 7 天 (168 小時) 內結算的短期事件
ORDER_TTL_SECONDS = 7200      # 限價掛單超過 2 小時未成交自動撤單
TAKE_PROFIT_PRICE = 0.985     # 買一價漲到 $0.985 提前止盈鎖利
STOP_LOSS_PCT = 0.12          # 買一價跌破成本 12% 果斷止損
TAKER_FEE_RATE = 0.015        # 僅在主動市價止盈/止損賣出時計算吃單費 (Maker 買入為 $0)
MAX_NEW_ORDERS_PER_RUN = 2    # 每次巡檢最多新掛 2 筆單，避免瞬間滿倉


def parse_json_list(val):
    if isinstance(val, list):
        return val
    if isinstance(val, str):
        try:
            return json.loads(val)
        except Exception:
            return []
    return []


def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            data.setdefault("initial_capital", INITIAL_CAPITAL)
            data.setdefault("cash", INITIAL_CAPITAL)
            data.setdefault("positions", [])
            data.setdefault("pending_orders", [])
            data.setdefault("closed_trades", [])
            data.setdefault("total_fees", 0.0)
            data.setdefault("total_slippage", 0.0)
            data.setdefault("realized_pnl", 0.0)
            return data
        except Exception as e:
            print(f"[警告] 讀取舊帳本失敗，將建立新帳本: {e}")

    return {
        "strategy": "v5.0_conservative_maker",
        "initial_capital": INITIAL_CAPITAL,
        "cash": INITIAL_CAPITAL,
        "positions": [],
        "pending_orders": [],
        "closed_trades": [],
        "total_fees": 0.0,
        "total_slippage": 0.0,
        "realized_pnl": 0.0,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }


def save_state(state):
    state["strategy"] = "v5.0_conservative_maker"
    state["updated_at"] = datetime.now(timezone.utc).isoformat()
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def get_orderbook(token_id):
    if not token_id:
        return None
    try:
        resp = requests.get(CLOB_BOOK_API, params={"token_id": str(token_id)}, timeout=10)
        if resp.status_code != 200:
            return None
        book = resp.json()
        bids = sorted(book.get("bids", []), key=lambda x: float(x["price"]), reverse=True)
        asks = sorted(book.get("asks", []), key=lambda x: float(x["price"]))
        if not bids or not asks:
            return None
        best_bid = float(bids[0]["price"])
        best_ask = float(asks[0]["price"])
        return best_bid, best_ask
    except Exception:
        return None


def check_market_resolution(market_id, outcome_index):
    if not market_id:
        return False, 0.0
    try:
        resp = requests.get(f"{GAMMA_API}/{market_id}", timeout=10)
        if resp.status_code != 200:
            return False, 0.0
        m = resp.json()
        if m.get("closed") is True:
            prices = parse_json_list(m.get("outcomePrices"))
            if len(prices) > outcome_index:
                final_p = float(prices[outcome_index])
                if final_p >= 0.99:
                    return True, 1.0
                if final_p <= 0.01:
                    return True, 0.0
        return False, 0.0
    except Exception:
        return False, 0.0


def run():
    state = load_state()
    now_ts = time.time()
    print(f"=== Polymarket v5.0 保守型掛單機器人 ({datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}) ===")

    # 1. 檢查現有持倉：結算、止盈、止損
    active_positions = []
    total_position_liq_value = 0.0

    for pos in state["positions"]:
        market_id = str(pos.get("market_id") or pos.get("id") or "")
        token_id = str(pos.get("token_id") or pos.get("asset_id") or "")
        outcome_idx = int(pos.get("outcome_index", 0))
        entry_price = float(pos.get("entry_price") or pos.get("avg_price") or pos.get("price") or 0.5)
        shares = float(pos.get("shares") or pos.get("size") or 0.0)
        cost_usdc = float(pos.get("cost_usdc") or (shares * entry_price))
        question = pos.get("question") or pos.get("title") or "未知事件"
        outcome_name = pos.get("outcome") or "Yes"

        resolved, settle_price = check_market_resolution(market_id, outcome_idx)
        if resolved:
            payout = round(shares * settle_price, 4)
            pnl = round(payout - cost_usdc, 4)
            state["cash"] = round(state["cash"] + payout, 4)
            state["realized_pnl"] = round(state["realized_pnl"] + pnl, 4)
            state["closed_trades"].append({
                "question": question,
                "outcome": outcome_name,
                "reason": "到期結算勝出" if settle_price > 0.5 else "到期結算歸零",
                "pnl": pnl,
                "closed_at": datetime.now(timezone.utc).isoformat(),
            })
            print(f"[結算] {question[:28]}... -> 回收 ${payout:.2f} (損益: {pnl:+.2f})")
            continue

        ob = get_orderbook(token_id)
        if ob:
            best_bid, _ = ob
            pos["last_bid"] = best_bid

            # 檢查自動止盈或硬止損
            if best_bid >= TAKE_PROFIT_PRICE or best_bid <= entry_price * (1.0 - STOP_LOSS_PCT):
                reason = "觸發止盈鎖利" if best_bid >= TAKE_PROFIT_PRICE else "觸發12%硬止損"
                gross = shares * best_bid
                sell_fee = round(gross * TAKER_FEE_RATE, 4)
                net_proceeds = round(gross - sell_fee, 4)
                pnl = round(net_proceeds - cost_usdc, 4)
                state["cash"] = round(state["cash"] + net_proceeds, 4)
                state["total_fees"] = round(state["total_fees"] + sell_fee, 4)
                state["realized_pnl"] = round(state["realized_pnl"] + pnl, 4)
                state["closed_trades"].append({
                    "question": question,
                    "outcome": outcome_name,
                    "reason": reason,
                    "pnl": pnl,
                    "closed_at": datetime.now(timezone.utc).isoformat(),
                })
                print(f"[{reason}] {question[:26]}... @ ${best_bid:.3f} -> 回收 ${net_proceeds:.2f} (損益: {pnl:+.2f})")
                continue
        else:
            best_bid = float(pos.get("last_bid", entry_price))

        liq_val = shares * best_bid * (1.0 - TAKER_FEE_RATE)
        total_position_liq_value += liq_val
        active_positions.append(pos)

    state["positions"] = active_positions

    # 2. 檢查限價掛單 (Maker Pending Orders) 是否成交或逾時撤單
    remaining_orders = []
    locked_order_cash = 0.0

    for order in state["pending_orders"]:
        token_id = str(order["token_id"])
        limit_price = float(order["limit_price"])
        usdc_amount = float(order["usdc_amount"])
        ob = get_orderbook(token_id)

        if ob and ob[1] <= limit_price:
            # 賣一價跌到掛單價以下，Maker 掛單成交 (0 手續費!)
            shares = round(usdc_amount / limit_price, 4)
            state["positions"].append({
                "market_id": order["market_id"],
                "token_id": token_id,
                "question": order["question"],
                "outcome": order["outcome"],
                "outcome_index": order["outcome_index"],
                "entry_price": limit_price,
                "last_bid": limit_price,
                "shares": shares,
                "cost_usdc": usdc_amount,
                "end_date": order.get("end_date", ""),
                "opened_at": datetime.now(timezone.utc).isoformat(),
            })
            total_position_liq_value += shares * limit_price * (1.0 - TAKER_FEE_RATE)
            print(f"[掛單成交 | 0手續費] {order['question'][:26]}... ({order['outcome']}) @ ${limit_price:.3f}")
        elif now_ts - float(order.get("created_ts", now_ts)) > ORDER_TTL_SECONDS:
            # 超過 2 小時未成交，自動撤單退回現金
            state["cash"] = round(state["cash"] + usdc_amount, 4)
            print(f"[逾時撤單] {order['question'][:28]}... -> 退回 ${usdc_amount:.2f}")
        else:
            locked_order_cash += usdc_amount
            remaining_orders.append(order)

    state["pending_orders"] = remaining_orders

    # 3. 尋找符合「高勝率 + 窄價差 + 短期結算」的新機會並掛單
    existing_ids = {str(p.get("market_id") or p.get("id")) for p in state["positions"]}
    existing_ids.update(str(o.get("market_id")) for o in state["pending_orders"])

    new_orders_placed = 0
    if (
        len(state["positions"]) + len(state["pending_orders"]) < MAX_POSITIONS
        and state["cash"] - ORDER_SIZE_USDC >= MIN_CASH_BUFFER
    ):
        try:
            resp = requests.get(
                GAMMA_API,
                params={
                    "active": "true",
                    "closed": "false",
                    "limit": 80,
                    "order": "volume24hr",
                    "ascending": "false",
                },
                timeout=15,
            )
            markets = resp.json() if resp.status_code == 200 else []
        except Exception as e:
            print(f"[警告] 獲取市場列表失敗: {e}")
            markets = []

        now_dt = datetime.now(timezone.utc)

        for m in markets:
            if new_orders_placed >= MAX_NEW_ORDERS_PER_RUN:
                break
            if len(state["positions"]) + len(state["pending_orders"]) >= MAX_POSITIONS:
                break
            if state["cash"] - ORDER_SIZE_USDC < MIN_CASH_BUFFER:
                break

            m_id = str(m.get("id", ""))
            if not m_id or m_id in existing_ids or not m.get("enableOrderBook"):
                continue

            # 檢查距離結算時間 (僅做 0.5 ~ 168 小時內的短期事件)
            end_str = m.get("endDate")
            if not end_str:
                continue
            try:
                end_dt = datetime.fromisoformat(end_str.replace("Z", "+00:00"))
                hours_left = (end_dt - now_dt).total_seconds() / 3600.0
                if not (0.5 <= hours_left <= MAX_HOURS_TO_END):
                    continue
            except Exception:
                continue

            # 檢查流動性與成交量
            liq = float(m.get("liquidity") or 0)
            vol24 = float(m.get("volume24hr") or 0)
            if liq < MIN_LIQUIDITY or vol24 < MIN_VOLUME_24H:
                continue

            outcomes = parse_json_list(m.get("outcomes"))
            prices = parse_json_list(m.get("outcomePrices"))
            token_ids = parse_json_list(m.get("clobTokenIds"))
            if not (len(outcomes) == len(prices) == len(token_ids) and len(outcomes) >= 2):
                continue

            for idx, p_str in enumerate(prices):
                try:
                    prob = float(p_str)
                except Exception:
                    continue
                if not (MIN_PROB <= prob <= MAX_PROB):
                    continue

                t_id = str(token_ids[idx])
                ob = get_orderbook(t_id)
                if not ob:
                    continue
                best_bid, best_ask = ob
                spread = round(best_ask - best_bid, 4)

                # 嚴格過濾價差 > $0.02 的盤口
                if spread <= 0 or spread > MAX_SPREAD:
                    continue
                if not (MIN_PROB <= best_bid <= MAX_PROB):
                    continue

                # 計算 Maker 限價單價格：排在買一最前面，且嚴格低於賣一價確保 0 手續費
                limit_price = round(best_bid + 0.001, 3) if spread > 0.002 else round(best_bid, 3)

                state["cash"] = round(state["cash"] - ORDER_SIZE_USDC, 4)
                locked_order_cash += ORDER_SIZE_USDC
                state["pending_orders"].append({
                    "market_id": m_id,
                    "token_id": t_id,
                    "question": m.get("question", ""),
                    "outcome": outcomes[idx],
                    "outcome_index": idx,
                    "limit_price": limit_price,
                    "usdc_amount": ORDER_SIZE_USDC,
                    "end_date": end_str,
                    "created_ts": now_ts,
                })
                existing_ids.add(m_id)
                new_orders_placed += 1
                print(
                    f"[新掛單 | 剩{hours_left:.0f}h] {m.get('question', '')[:26]}... "
                    f"({outcomes[idx]}) 限價 ${limit_price:.3f} (價差 ${spread:.3f})"
                )
                break

    save_state(state)

    # 4. 印出精簡清晰的資產與明細報表
    total_equity = state["cash"] + locked_order_cash + total_position_liq_value
    net_pnl = total_equity - float(state["initial_capital"])
    net_pnl_pct = (net_pnl / float(state["initial_capital"])) * 100.0

    print("-" * 52)
    print(f"可用現金 (USDC)      : ${state['cash']:.2f}")
    print(f"掛單排隊中資金       : ${locked_order_cash:.2f} ({len(state['pending_orders'])} 筆)")
    print(f"持倉即時變現價值     : ${total_position_liq_value:.2f} ({len(state['positions'])} 筆)")
    print(f"場內總資產           : ${total_equity:.2f}")
    print(f"場內純交易損益       : ${net_pnl:+.2f} ({net_pnl_pct:+.2f}%)")
    print(f"  ├─ 累計交易手續費  : -${state['total_fees']:.4f} (Maker 進場全免)")
    print(f"  └─ 已實現平倉損益  : ${state['realized_pnl']:+.2f}")
    print("-" * 52)

    if state["positions"]:
        print("【目前持倉明細】")
        for p in state["positions"]:
            ep = float(p.get("entry_price") or p.get("avg_price") or 0)
            lb = float(p.get("last_bid") or ep)
            sh = float(p.get("shares") or p.get("size") or 0)
            u_pnl = (lb - ep) * sh
            print(f"  • {p.get('question', '')[:30]}... [{p.get('outcome')}] 成本 ${ep:.3f} -> 現價 ${lb:.3f} ({u_pnl:+.2f})")

    if state["pending_orders"]:
        print("【排隊掛單明細 (0 手續費等待成交)】")
        for o in state["pending_orders"]:
            print(f"  • {o['question'][:30]}... [{o['outcome']}] 掛買價 ${o['limit_price']:.3f} (${o['usdc_amount']:.0f})")


if __name__ == "__main__":
    run()
