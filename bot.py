# === BOT TRADING XAUUSD — vProd HOTFIX OR (Riesgo 0.2%, BE+Locks, Gestión siempre activa, K-de-3 con K=1 por defecto) ===
# FECHA: 2025-09-10

import MetaTrader5 as mt5
import pandas as pd
import time
from datetime import datetime, timedelta
import os, logging, json, math, re
from collections import defaultdict

symbol = "XAUUSD"

# ===== Riesgo y límites =====
RISK_PCT = 0.2                 # % del balance por trade (aprox)
ATR_STOP_MULT = 0.5            # stop teórico = 0.5 * ATR(M1)
monto_maximo = 50_000          # tope nocional por ticket
MARGIN_BUFFER = 0.90
CONTRACT_SIZE_FALLBACK = 100.0

# ===== Objetivos / protecciones por PnL =====
TARGET_USD_PER_TRADE = 25.0
MICRO_STOP_USD       = -1.20
BE_ARM_AT_USD        = 1.0
LADDER_LOCKS = [(8.0,3.0),(15.0,8.0),(25.0,15.0)]  # (nivel, mínimo asegurado)

DAILY_STOP_USD = -500
DAILY_HARD_STOP_FLOAT_USD = -400

# ===== Indicadores / señales =====
roc_period = 7
roc_umbral_compra = -0.15
rsi_period = 14
macd_fast, macd_slow, macd_signal = 12, 26, 9

# === Entrada por "K-de-3" pilares (ROC, RSI/Daily, MACD)
#    K se define por env var: MIN_SIGNALS (default 1 para OR puro)
REQUIERE_MACD = bool(int(os.getenv("REQUIERE_MACD", "0")))  # 0: no obligatorio (default), 1: obligatorio
MIN_SIGNALS   = int(os.getenv("MIN_SIGNALS", "1"))          # 1=OR puro, 2 o 3 si quieres más filtro
RSI_M1_MAX, RSI_M15_MAX = 55, 60
DAILY_MAX = 1.0

ENTRY_COOLDOWN_MIN = 20
MAX_OPEN_BUYS = 1
ATR_REENTRY_MULT = 0.6

# ===== Filtros de mercado =====
TRADING_HOURS = (7, 17)        # 07:00–17:00
MIN_ATR_M1 = 0.8               # en precio
MAX_SPREAD_TO_ATR = 0.25

# ===== Logs / estado =====
log_folder = r"C:\trading\logs"
os.makedirs(log_folder, exist_ok=True)
dias_retenidos = 30
magic_number_flexible = 1001

log_session_filename = datetime.now().strftime("%Y%m%d_%H%M%S_bot.log")
log_path_full = os.path.join(log_folder, log_session_filename)
logging.basicConfig(level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[logging.FileHandler(log_path_full, encoding='utf-8'),
              logging.StreamHandler()])

def safe_comment(raw: str, maxlen: int = 28) -> str:
    return re.sub(r'[^A-Za-z0-9_-]+', '_', str(raw))[:maxlen]

def _round_step_down(value, step):
    if step <= 0: return value
    return math.floor(value / step) * step

def mercado_apto_para_trading(symbol, max_age_sec=10):
    tick = mt5.symbol_info_tick(symbol); info = mt5.symbol_info(symbol)
    if not tick or not info: return False
    if (time.time() - getattr(tick, "time", 0)) > max_age_sec: return False
    modos_ok = {getattr(mt5,"SYMBOL_TRADE_MODE_FULL",0),
                getattr(mt5,"SYMBOL_TRADE_MODE_LONGONLY",2),
                getattr(mt5,"SYMBOL_TRADE_MODE_SHORTONLY",3)}
    return getattr(info, "trade_mode", -1) in modos_ok

def order_send_safe(request: dict):
    def _send(req):
        try: return mt5.order_send(req)
        except Exception: return None
    res = _send(request)
    if res is None:
        err = mt5.last_error()
        if err and 'Invalid "comment"' in str(err):
            req2 = dict(request); req2.pop('comment', None)
            logging.warning("🔁 Reintentando sin comentario.")
            return _send(req2)
    return res

# ===== INDICADORES =====
def get_roc(df, period):
    if len(df) <= period + 1: return None
    return ((df['close'].iloc[-1] - df['close'].iloc[-period - 1]) / df['close'].iloc[-period - 1]) * 100

def get_rsi(df, period):
    delta = df['close'].diff()
    gain = delta.where(delta > 0, 0.0); loss = -delta.where(delta < 0, 0.0)
    avg_gain = gain.rolling(window=period).mean(); avg_loss = loss.rolling(window=period).mean()
    rs = avg_gain / avg_loss.replace(0, 1e-9)
    return 100.0 - (100.0 / (1.0 + rs))

def get_macd(df, fast, slow, signal):
    exp1 = df['close'].ewm(span=fast, adjust=False).mean()
    exp2 = df['close'].ewm(span=slow, adjust=False).mean()
    macd = exp1 - exp2
    signal_line = macd.ewm(span=signal, adjust=False).mean()
    return macd, signal_line

def get_atr(timeframe=mt5.TIMEFRAME_M1, period=14, bars=200):
    rates = mt5.copy_rates_from_pos(symbol, timeframe, 0, bars)
    if rates is None or len(rates) < period + 2: return None
    df = pd.DataFrame(rates)
    high, low, close = df['high'], df['low'], df['close']
    prev_close = close.shift(1)
    tr = pd.concat([(high - low), (high - prev_close).abs(), (low - prev_close).abs()], axis=1).max(axis=1)
    return float(tr.ewm(span=period, adjust=False).mean().iloc[-1])

def get_daily_pct_change():
    daily = mt5.copy_rates_from_pos(symbol, mt5.TIMEFRAME_D1, 0, 2)
    tick = mt5.symbol_info_tick(symbol)
    if daily is None or len(daily) < 2 or tick is None: return None
    open_today = daily[-1]['open']
    return ((tick.bid - open_today) / open_today) * 100

# ===== PnL diario =====
def pnl_realizado_hoy():
    start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0); end = datetime.now()
    deals = mt5.history_deals_get(start, end); pnl = 0.0
    if deals:
        for d in deals:
            if getattr(d, "entry", None) == mt5.DEAL_ENTRY_OUT:
                pnl += float(getattr(d,"profit",0.0)) + float(getattr(d,"commission",0.0)) + float(getattr(d,"swap",0.0))
    return pnl

def alcanzado_daily_stop():
    pnl = pnl_realizado_hoy()
    if pnl <= DAILY_STOP_USD:
        logging.warning(f"🛑 Daily stop alcanzado: {pnl:.2f} USD.")
        return True
    return False

def conectar_mt5():
    mt5.shutdown(); time.sleep(1)
    if not mt5.initialize():
        logging.critical("❌ No se pudo inicializar MT5.")
        return False
    acc = mt5.account_info()
    if acc:
        logging.info("\n──────────────────────────────────────────")
        logging.info("🧠 CONEXIÓN ESTABLECIDA")
        logging.info(f"Login: {acc.login}  Balance: {acc.balance:.2f} USD")
        logging.info(f"MIN_SIGNALS={MIN_SIGNALS}  REQUIERE_MACD={int(REQUIERE_MACD)}")
        logging.info("──────────────────────────────────────────")
    return True

# ===== Lote por riesgo =====
def calcular_lote_por_riesgo(atr_m1, price_ask):
    sym = mt5.symbol_info(symbol); acc = mt5.account_info()
    if not sym or not acc or not atr_m1 or atr_m1 <= 0: return None
    stop_dist = max(atr_m1 * ATR_STOP_MULT, 0.3)  # piso anti-lotes enormes
    risk_usd = max(acc.balance * (RISK_PCT/100.0), abs(MICRO_STOP_USD))
    contract = float(getattr(sym, "trade_contract_size", CONTRACT_SIZE_FALLBACK) or CONTRACT_SIZE_FALLBACK)
    raw_vol = risk_usd / (stop_dist * contract)

    vol_min  = float(getattr(sym, "volume_min", 0.01) or 0.01)
    vol_step = float(getattr(sym, "volume_step", 0.01) or 0.01)
    vol_max  = float(getattr(sym, "volume_max", 100.0) or 100.0)

    vol = max(vol_min, min(vol_max, _round_step_down(raw_vol, vol_step)))

    nocional = vol * contract * price_ask
    if nocional > monto_maximo:
        vol = _round_step_down(monto_maximo / (contract * price_ask), vol_step)
        vol = max(vol_min, min(vol_max, vol))
    return round(vol, 3)

# ===== Estado por ticket: peak & be =====
STATE = defaultdict(lambda: {"peak": -1e9, "be": False})

# ===== Entradas =====
def enviar_orden_compra(condiciones, atr_m1):
    sym = mt5.symbol_info(symbol)
    if sym is None:
        logging.error(f"❌ Símbolo {symbol} no encontrado."); return
    if not sym.visible: mt5.symbol_select(symbol, True)
    tick = mt5.symbol_info_tick(symbol)
    if not tick or tick.ask <= 0:
        logging.error("❌ Precio inválido o conexión inactiva."); return

    volume = calcular_lote_por_riesgo(atr_m1, tick.ask)
    if not volume:
        logging.error("❌ No se pudo calcular lote por riesgo."); return

    # Checar margen
    req_margin = mt5.order_calc_margin(mt5.ORDER_TYPE_BUY, symbol, volume, tick.ask)
    acc = mt5.account_info()
    if req_margin is not None and acc and req_margin > acc.margin_free * MARGIN_BUFFER:
        logging.info("⛔ Margen insuficiente según MARGIN_BUFFER."); return

    price = round(tick.ask, sym.digits)
    comment = safe_comment(f"BUY_{datetime.now().strftime('%H%M')}_{'_'.join(condiciones)}")

    req = {"action": mt5.TRADE_ACTION_DEAL, "symbol": symbol, "volume": volume,
           "type": mt5.ORDER_TYPE_BUY, "price": price, "deviation": 20,
           "magic": magic_number_flexible, "comment": comment,
           "type_time": mt5.ORDER_TIME_GTC, "type_filling": mt5.ORDER_FILLING_IOC}

    logging.info(f"\n📦 ORDEN ENVIADA  • Vol:{volume} • Precio:{price} • Coment:{comment}")
    try:
        check = mt5.order_check(req)
        if check is not None:
            logging.info(f"✅ order_check retcode={getattr(check,'retcode',None)} comment={getattr(check,'comment',None)}")
        result = order_send_safe(req)
        if result is None:
            logging.critical(f"🔥 order_send devolvió None. Último error: {mt5.last_error()}"); return
        logging.info(f"✅ ORDEN EJECUTADA — deal={getattr(result,'deal',None)} ret={getattr(result,'retcode',None)} ({getattr(result,'comment',None)})")
    except Exception as e:
        logging.critical(f"🔥 EXCEPCIÓN en order_send: {e}", exc_info=True)

def ejecutar_bot():
    if not conectar_mt5(): return
    now = datetime.now()
    hora = now.hour
    if not (TRADING_HOURS[0] <= hora <= TRADING_HOURS[1]):
        logging.info("🕓 Fuera de horario. No se opera."); return

    logging.info(f"\n🕒 EJECUCIÓN — {now.strftime('%Y-%m-%d %H:%M:%S')}")
    tf_m1  = mt5.copy_rates_from_pos(symbol, mt5.TIMEFRAME_M1, 0, 120)
    tf_m10 = mt5.copy_rates_from_pos(symbol, mt5.TIMEFRAME_M10, 0, 120)
    tf_m15 = mt5.copy_rates_from_pos(symbol, mt5.TIMEFRAME_M15, 0, 120)
    if any(df is None for df in [tf_m1, tf_m10, tf_m15]):
        logging.error("❌ No se pudo obtener datos de timeframes."); return

    df_m1, df_m10, df_m15 = pd.DataFrame(tf_m1), pd.DataFrame(tf_m10), pd.DataFrame(tf_m15)
    roc_m1, roc_m10 = get_roc(df_m1, roc_period), get_roc(df_m10, roc_period)
    df_m1['rsi'], df_m15['rsi'] = get_rsi(df_m1, rsi_period), get_rsi(df_m15, rsi_period)
    macd, signal = get_macd(df_m1, macd_fast, macd_slow, macd_signal)
    rsi_m1, rsi_m15 = float(df_m1['rsi'].iloc[-1]), float(df_m15['rsi'].iloc[-1])
    macd_now, macd_prev1 = float(macd.iloc[-1]), float(macd.iloc[-2])
    signal_now, signal_prev1 = float(signal.iloc[-1]), float(signal.iloc[-2])
    daily_change = get_daily_pct_change()
    daily_str = "nan" if daily_change is None else f"{daily_change:.2f}"

    # === Señales base ===
    cond_rsi   = ((rsi_m1 <= RSI_M1_MAX) and (rsi_m15 <= RSI_M15_MAX) and ((daily_change is None) or (daily_change <= DAILY_MAX)))
    cond_roc_m1  = (roc_m1 is not None and roc_m1 <= roc_umbral_compra)
    cond_roc_m10 = (roc_m10 is not None and roc_m10 <= roc_umbral_compra)

    # MACD rebote: acepta pendiente positiva bajo 0 O cruce al alza bajo 0
    macd_rising_neg = (macd_now > macd_prev1 and macd_now < 0.0)
    macd_cross_up   = (macd_prev1 <= signal_prev1 and macd_now > signal_now and macd_now < 0.0)
    cond_macd = (macd_rising_neg or macd_cross_up)

    # === Pilares K-de-3 ===
    pillar_roc  = (cond_roc_m1 or cond_roc_m10)
    pillar_rsi  = cond_rsi
    pillar_macd = cond_macd

    pillars = {
        "ROC": pillar_roc,
        "RSI/Daily%": pillar_rsi,
        "MACD": pillar_macd
    }
    activos = [k for k, ok in pillars.items() if ok]
    k = len(activos)

    # === Logs de detalle ===
    logging.info("— Señales (detalle) —")
    logging.info(f"  ROC_M1: {'✅' if cond_roc_m1 else '❌'} ({'nan' if roc_m1 is None else f'{roc_m1:.2f}'})")
    logging.info(f"  ROC_M10:{'✅' if cond_roc_m10 else '❌'} ({'nan' if roc_m10 is None else f'{roc_m10:.2f}'})")
    logging.info(f"  RSI/D1: {'✅' if pillar_rsi else '❌'} (M1={rsi_m1:.2f}, M15={rsi_m15:.2f}, D1={daily_str})")
    logging.info(f"  MACD  : {'✅' if pillar_macd else '❌'} (MACD Now={macd_now:.5f}, Sig Now={signal_now:.5f})")
    logging.info(f"— Pilares activos: {k}/3 (MIN_SIGNALS={MIN_SIGNALS}) → {', '.join(activos) if activos else 'ninguno'}")

    # === Reglas de disparo ===
    if REQUIERE_MACD and not pillar_macd:
        logging.info("⛔ MACD requerido no cumple. No se envía orden.")
        return

    if k < MIN_SIGNALS:
        logging.info(f"⛔ Pilares insuficientes: {k}/3 (requiere {MIN_SIGNALS}).")
        return

    tick_now = mt5.symbol_info_tick(symbol); info = mt5.symbol_info(symbol)
    if not tick_now or not info:
        logging.error("❌ No hay tick/info."); return

    # Filtro volatilidad
    atr_m1 = get_atr(mt5.TIMEFRAME_M1, 14)
    if atr_m1 is None or atr_m1 < MIN_ATR_M1:
        logging.info(f"⛔ ATR bajo ({atr_m1})."); return
    spread = abs(tick_now.ask - tick_now.bid)
    if atr_m1 > 0 and (spread/atr_m1) > MAX_SPREAD_TO_ATR:
        logging.info(f"⛔ Spread/ATR alto ({spread/atr_m1:.2f})."); return

    # Control de posiciones y reentrada
    posiciones = mt5.positions_get(symbol=symbol) or []
    open_buys = [p for p in posiciones if p.type == mt5.ORDER_TYPE_BUY and p.magic == magic_number_flexible]
    if len(open_buys) >= MAX_OPEN_BUYS:
        logging.info(f"⛔ Máximo de compras abiertas alcanzado ({len(open_buys)}/{MAX_OPEN_BUYS})."); return
    if open_buys and abs(tick_now.ask - open_buys[-1].price_open) < ATR_REENTRY_MULT * atr_m1:
        logging.info(f"⛔ Entrada muy cerca de la anterior (Δ<{ATR_REENTRY_MULT}×ATR)."); return

    if alcanzado_daily_stop(): return
    enviar_orden_compra(activos if activos else ["OR_1of3"], atr_m1)

# ===== Gestión SIEMPRE ACTIVA =====
def gestionar_pnl_positions():
    pos_list = mt5.positions_get(symbol=symbol) or []
    if not pos_list: return
    tick = mt5.symbol_info_tick(symbol); info = mt5.symbol_info(symbol)
    if not tick or not info: return
    digits = info.digits

    for p in pos_list:
        if p.magic != magic_number_flexible or p.type != mt5.ORDER_TYPE_BUY: 
            continue

        pnl = float(p.profit or 0.0)
        st = STATE[p.ticket]
        st["peak"] = max(st["peak"], pnl)

        # 1) Micro-stop
        if pnl <= MICRO_STOP_USD:
            req = {"action": mt5.TRADE_ACTION_DEAL, "symbol": symbol, "position": p.ticket,
                   "volume": p.volume, "type": mt5.ORDER_TYPE_SELL, "price": round(tick.bid, digits),
                   "deviation": 50, "magic": magic_number_flexible, "comment": safe_comment("micro-stop"),
                   "type_time": mt5.ORDER_TIME_GTC, "type_filling": mt5.ORDER_FILLING_IOC}
            res = order_send_safe(req)
            logging.info(f"🚫 Micro-stop ticket {p.ticket} pnl={pnl:.2f} → ret={getattr(res,'retcode',None)}")
            STATE.pop(p.ticket, None)
            continue

        # 2) Target total
        if pnl >= TARGET_USD_PER_TRADE:
            req = {"action": mt5.TRADE_ACTION_DEAL, "symbol": symbol, "position": p.ticket,
                   "volume": p.volume, "type": mt5.ORDER_TYPE_SELL, "price": round(tick.bid, digits),
                   "deviation": 50, "magic": magic_number_flexible, "comment": safe_comment("take+$25"),
                   "type_time": mt5.ORDER_TIME_GTC, "type_filling": mt5.ORDER_FILLING_IOC}
            res = order_send_safe(req)
            logging.info(f"🎯 Target +$25 ticket {p.ticket} pnl={pnl:.2f} → ret={getattr(res,'retcode',None)}")
            STATE.pop(p.ticket, None)
            continue

        # 3) Break-even real (usa flag)
        if not st["be"] and pnl >= BE_ARM_AT_USD:
            st["be"] = True
            logging.info(f"🟩 BE ARMADO ticket {p.ticket} (pnl={pnl:.2f})")
        elif st["be"] and pnl <= 0.0:
            req = {"action": mt5.TRADE_ACTION_DEAL, "symbol": symbol, "position": p.ticket,
                   "volume": p.volume, "type": mt5.ORDER_TYPE_SELL, "price": round(tick.bid, digits),
                   "deviation": 50, "magic": magic_number_flexible, "comment": safe_comment("break-even"),
                   "type_time": mt5.ORDER_TIME_GTC, "type_filling": mt5.ORDER_FILLING_IOC}
            res = order_send_safe(req)
            logging.info(f"🟩 BE ejecutado ticket {p.ticket} → ret={getattr(res,'retcode',None)}")
            STATE.pop(p.ticket, None)
            continue

        # 4) Locks por pico de PnL
        for level, lock in LADDER_LOCKS:
            if st["peak"] >= level and pnl <= lock:
                req = {"action": mt5.TRADE_ACTION_DEAL, "symbol": symbol, "position": p.ticket,
                       "volume": p.volume, "type": mt5.ORDER_TYPE_SELL, "price": round(tick.bid, digits),
                       "deviation": 50, "magic": magic_number_flexible, "comment": safe_comment(f"lock@{int(level)}"),
                       "type_time": mt5.ORDER_TIME_GTC, "type_filling": mt5.ORDER_FILLING_IOC}
                res = order_send_safe(req)
                logging.info(f"🔒 Lock {lock} ticket {p.ticket} peak={st['peak']:.2f} pnl={pnl:.2f} → ret={getattr(res,'retcode',None)}")
                STATE.pop(p.ticket, None)
                break

def pnl_flotante_total():
    pos = mt5.positions_get(symbol=symbol) or []
    return sum(float(p.profit) for p in pos if p.symbol == symbol and p.type == mt5.ORDER_TYPE_BUY and p.magic == magic_number_flexible)

def gestionar_hard_stop_total():
    total = pnl_flotante_total()
    if total <= DAILY_HARD_STOP_FLOAT_USD:
        tick = mt5.symbol_info_tick(symbol); info = mt5.symbol_info(symbol)
        if not tick or not info: return
        digits = info.digits
        for p in mt5.positions_get(symbol=symbol) or []:
            if p.magic != magic_number_flexible or p.type != mt5.ORDER_TYPE_BUY: continue
            order_send_safe({"action": mt5.TRADE_ACTION_DEAL, "symbol": symbol, "position": p.ticket,
                             "volume": p.volume, "type": mt5.ORDER_TYPE_SELL, "price": round(tick.bid, digits),
                             "deviation": 50, "magic": magic_number_flexible, "comment": safe_comment("daily-hard-stop")})
        logging.critical(f"⛔ Hard stop TOTAL activado: flotante={total:.2f} USD")

def eliminar_logs_antiguos():
    limite = datetime.now() - timedelta(days=dias_retenidos)
    for archivo in os.listdir(log_folder):
        ruta = os.path.join(log_folder, archivo)
        if os.path.isfile(ruta) and archivo.endswith("_bot.log"):
            if datetime.fromtimestamp(os.path.getmtime(ruta)) < limite:
                os.remove(ruta); logging.info(f"🗑️ Log eliminado: {archivo}")

# ===== LOOP =====
if __name__ == "__main__":
    logging.info("🚀 Bot Iniciado (Riesgo 0.2% • BE+$1 • TP+$25 • Locks • Filtros • Gestión SIEMPRE • Entradas K-de-3)")
    eliminar_logs_antiguos()
    while True:
        try:
            if not mt5.account_info():
                conectar_mt5(); time.sleep(1)

            # Gestión SIEMPRE ACTIVA
            gestionar_hard_stop_total()
            gestionar_pnl_positions()

            # Solo las ENTRADAS dependen del mercado apto
            if mercado_apto_para_trading(symbol):
                ejecutar_bot()
            else:
                logging.info("⏸️ Mercado no operable para ENTRAR ahora. (Gestión sigue activa)")

            if alcanzado_daily_stop():
                time.sleep(30)

        except Exception as e:
            logging.critical(f"🔥 ERROR CRÍTICO: {e}", exc_info=True)

        eliminar_logs_antiguos()
        sleep_secs = 60 - datetime.now().second
        if sleep_secs <= 0: sleep_secs = 1
        time.sleep(sleep_secs)
