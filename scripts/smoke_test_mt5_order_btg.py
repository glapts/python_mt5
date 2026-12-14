"""
scripts/smoke_test_mt5_order_btg.py
========================================================================================
Homologação cirúrgica e fail-closed de roteamento no terminal MetaTrader 5 (B3).
Útil para validar `BancoBTGPactual-PRD` (que não oferece conta Demo) somente após
concluir a fase de `PAPER_LIVE`.

Modos:
  1. Padrão (somente leitura / `order_check`):
       .venv\\Scripts\\python.exe scripts\\smoke_test_mt5_order_btg.py --symbol WIN
     Inspeciona conta (`DEMO` vs `REAL`, `NETTING` vs `HEDGING`), símbolo, `filling_mode`,
     `type_time` (`ORDER_TIME_SPECIFIED` vs fallback `ORDER_TIME_DAY`) e valida uma
     `BUY_LIMIT` 1.000 pts abaixo do Bid via `mt5.order_check()` sem enviar ordem.

  2. Envio e cancelamento imediato (`--send-and-cancel`):
       .venv\\Scripts\\python.exe scripts\\smoke_test_mt5_order_btg.py --symbol WIN --offset-pts 1000 --send-and-cancel --confirm-real
     Exige em conta REAL/PRD:
       - `MT5_ALLOW_REAL_TRADING=true` no ambiente ou `.env`;
       - flag `--confirm-real` na linha de comando;
       - confirmação interativa digitando o código exato do contrato (ex.: `WINZ26`).
     Pendura estritamente 1 contrato `BUY_LIMIT` com distância mínima forçada de 500 pts
     abaixo do Bid (padrão: 1.000 pts), aguarda `--wait-seconds` (padrão: 2s) para validar
     `magic`/`comment`/`type_time` em `orders_get()` e cancela sempre no bloco `finally`.
========================================================================================
"""

from __future__ import annotations

import argparse
import csv
import os
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from core.contract import TZ_BRASILIA, resolve_symbol, round_to_tick
from feeds.mt5_order_router import (
    ACCOUNT_TRADE_MODE_DEMO,
    ACCOUNT_TRADE_MODE_REAL,
    MT5OrderRouter,
    ORDER_TIME_DAY,
    ORDER_TIME_SPECIFIED,
    ORDER_TYPE_BUY_LIMIT,
    TRADE_ACTION_PENDING,
    TRADE_ACTION_REMOVE,
    TRADE_RETCODE_DONE,
    TRADE_RETCODE_INVALID_EXPIRATION,
    TRADE_RETCODE_PLACED,
    _PRD_SERVER_TOKENS,
    _int_field,
)
from feeds.mt5_provider import MT5Config, MT5Provider, _field, _parse_bool, load_dotenv_file

SMOKE_MAGIC = 20269999
MIN_SAFE_OFFSET_PTS = 500.0
MARGIN_MODE_LABELS = {
    0: "RETAIL_NETTING",
    1: "EXCHANGE (NETTING B3)",
    2: "RETAIL_HEDGING",
}


def is_real_or_prd_account(trade_mode: Any, server: str) -> bool:
    """Retorna True sempre que a conta não for explicitamente DEMO ou o servidor parecer PRD."""
    server_upper = str(server or "").upper()
    if trade_mode != ACCOUNT_TRADE_MODE_DEMO:
        return True
    return any(tok in server_upper for tok in _PRD_SERVER_TOKENS)


def validate_smoke_send_gate(
    trade_mode: Any,
    server: str,
    offset_pts: float,
    allow_real_env: bool,
    confirm_real_cli: bool,
    term_trade_allowed: bool,
    acct_trade_allowed: bool,
) -> Tuple[bool, str]:
    """Trava física fail-closed antes de chamar `order_send()` no smoke test."""
    if float(offset_pts) < MIN_SAFE_OFFSET_PTS:
        return (
            False,
            f"OFFSET_TOO_CLOSE: offset_pts={offset_pts:.1f} < mínimo seguro de {MIN_SAFE_OFFSET_PTS:.1f} pts abaixo do Bid.",
        )
    if not term_trade_allowed:
        return False, "ALGO_TRADING_DISABLED: ative o botão 'Algo Trading' (verde) no terminal MT5."
    if not acct_trade_allowed:
        return False, "ACCOUNT_TRADE_DISABLED: a conta conectada não permite negociação."
    if is_real_or_prd_account(trade_mode, server):
        if not allow_real_env:
            return False, "REAL_LOCK_ENV_MISSING: defina MT5_ALLOW_REAL_TRADING=true no .env para smoke test em conta REAL/PRD."
        if not confirm_real_cli:
            return False, "REAL_LOCK_CLI_MISSING: informe --confirm-real para smoke test em conta REAL/PRD."
    return True, "OK"


def build_far_buy_limit_price(bid: float, offset_pts: float, tick_size: float) -> float:
    """Calcula preço `BUY_LIMIT` distante abaixo do Bid respeitando o tick mínimo."""
    if bid <= 0.0:
        raise ValueError(f"Bid inválido: {bid}")
    if offset_pts < MIN_SAFE_OFFSET_PTS:
        raise ValueError(f"offset_pts ({offset_pts}) deve ser >= {MIN_SAFE_OFFSET_PTS}.")
    price = round_to_tick(float(bid) - float(offset_pts), float(tick_size or 5.0))
    if price <= 0.0 or price >= bid:
        raise ValueError(f"Preço calculado inválido ({price}) para Bid={bid}.")
    return price


def _append_audit(audit_path: Path, mode_lbl: str, action: str, accepted: bool, symbol: str, price: float, ticket: Optional[int], retcode: Optional[int], reason: str) -> None:
    try:
        audit_path.parent.mkdir(parents=True, exist_ok=True)
        is_new = not audit_path.is_file() or audit_path.stat().st_size == 0
        with audit_path.open("a", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh, delimiter=";")
            if is_new:
                writer.writerow(MT5OrderRouter.AUDIT_HEADERS)
            writer.writerow(
                [
                    datetime.now(TZ_BRASILIA).isoformat(),
                    mode_lbl,
                    action,
                    accepted,
                    "SMOKE_TEST",
                    symbol,
                    "LONG",
                    "1",
                    f"{price:.2f}",
                    "",
                    "",
                    "" if ticket is None else str(ticket),
                    "" if retcode is None else str(retcode),
                    reason,
                ]
            )
    except OSError as exc:
        print(f"[AVISO] Falha ao gravar auditoria CSV ({audit_path}): {exc}")


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
    except Exception:
        pass

    parser = argparse.ArgumentParser(description="Smoke test cirúrgico de roteamento MT5 (1 ct BUY_LIMIT distante + cancelamento)")
    parser.add_argument("--symbol", type=str, default=None, help="Ativo alvo (padrão: WIN vigente)")
    parser.add_argument("--offset-pts", type=float, default=1000.0, help="Distância abaixo do Bid em pontos (mínimo: 500, padrão: 1000)")
    parser.add_argument("--wait-seconds", type=float, default=2.0, help="Segundos antes de cancelar a ordem (0.5 a 10.0, padrão: 2.0)")
    parser.add_argument("--terminal-path", type=str, default=None, help="Caminho explícito para terminal64.exe")
    parser.add_argument("--send-and-cancel", action="store_true", help="Envia 1 ct BUY_LIMIT distante e cancela imediatamente")
    parser.add_argument("--confirm-real", action="store_true", help="Confirmação obrigatória junto com MT5_ALLOW_REAL_TRADING=true em conta REAL/PRD")
    args = parser.parse_args()

    wait_sec = min(10.0, max(0.5, float(args.wait_seconds)))
    load_dotenv_file()
    allow_real_env = _parse_bool(os.getenv("MT5_ALLOW_REAL_TRADING"), False)
    audit_raw = os.getenv("MT5_AUDIT_CSV_PATH", "").strip()
    audit_path = Path(audit_raw) if audit_raw else (BASE_DIR / "data" / "execucoes_mt5.csv")
    if not audit_path.is_absolute():
        audit_path = BASE_DIR / audit_path

    cfg = MT5Config.from_env()
    if args.terminal_path:
        cfg.terminal_path = args.terminal_path
    symbol = resolve_symbol(args.symbol or cfg.default_symbol)
    mode_lbl = "SMOKE_SEND" if args.send_and_cancel else "SMOKE_CHECK"

    print("=" * 82)
    print(f"PYTHON_MT5 — SMOKE TEST DE ROTEAMENTO ({mode_lbl})")
    print(f" Ativo: {symbol} | Volume fixo: 1 ct | Offset BUY_LIMIT: -{args.offset_pts:.0f} pts | Magic: {SMOKE_MAGIC}")
    print("=" * 82)

    provider = MT5Provider(config=cfg)
    if not provider.connect():
        print(f"[ERRO] {provider.last_error}")
        return 1

    try:
        client = provider._client
        assert client is not None
        term = client.terminal_info()
        acct = client.account_info()
        if term is None or acct is None or not bool(_field(term, "connected", False)):
            print("[ERRO] Terminal MT5 desconectado ou sem conta logada.")
            return 1

        login = _field(acct, "login", None)
        server = str(_field(acct, "server", "") or "")
        trade_mode = _field(acct, "trade_mode", None)
        margin_mode = _int_field(acct, "margin_mode", -1)
        balance = float(_field(acct, "balance", 0.0) or 0.0)
        margin_free = float(_field(acct, "margin_free", 0.0) or 0.0)
        term_trade = bool(_field(term, "trade_allowed", False))
        acct_trade = bool(_field(acct, "trade_allowed", True))
        mode_name = "DEMO" if trade_mode == ACCOUNT_TRADE_MODE_DEMO else ("REAL" if trade_mode == ACCOUNT_TRADE_MODE_REAL else str(trade_mode))

        print(f"[CONTA] Login={login} | Servidor={server} | Tipo={mode_name} (trade_mode={trade_mode})")
        print(f"[CONTA] MarginMode={MARGIN_MODE_LABELS.get(margin_mode, margin_mode)} | Balance={balance:.2f} | MarginFree={margin_free:.2f}")
        print(f"[CONTA] AlgoTrading(terminal)={term_trade} | TradeAllowed(conta)={acct_trade}")
        if margin_mode in (0, 1):
            print("[NOTA]  Conta NETTING: nunca opere manualmente o mesmo contrato enquanto o robô estiver em REAL_1CT.")

        resolved = provider.ensure_symbol(symbol)
        if not resolved:
            print(f"[ERRO] {provider.last_error}")
            return 2

        info = client.symbol_info(resolved)
        snap = provider.get_quote_snapshot(resolved)
        if info is None or snap is None or not snap.bid or snap.bid <= 0.0:
            print("[ERRO] Cotação Bid indisponível (mercado fechado ou ativo sem book).")
            return 2

        tick_size = float(_field(info, "trade_tick_size", 5.0) or 5.0)
        tick_value = float(_field(info, "trade_tick_value", 0.0) or 0.0)
        stops_level = int(_field(info, "trade_stops_level", 0) or 0)
        exemode = int(_field(info, "trade_exemode", 0) or 0)
        fill_mask = int(_field(info, "filling_mode", 0) or 0)
        filling = MT5OrderRouter(provider=provider).select_filling_mode(info)
        limit_px = build_far_buy_limit_price(snap.bid, args.offset_pts, tick_size)

        print(
            f"[ATIVO] {resolved} | Bid={snap.bid:.2f} | Ask={snap.ask} | Last={snap.last} | "
            f"tick_size={tick_size} | tick_value={tick_value} | stops_level={stops_level} | "
            f"exemode={exemode} | filling_mask={fill_mask} -> filling={filling}"
        )
        print(f"[ORDEM] BUY_LIMIT 1 ct @ {limit_px:.2f} (Bid - {snap.bid - limit_px:.0f} pts)")

        exp_dt = datetime.now(TZ_BRASILIA) + timedelta(minutes=5)
        req: Dict[str, Any] = {
            "action": provider._const("TRADE_ACTION_PENDING", TRADE_ACTION_PENDING),
            "symbol": resolved,
            "volume": 1.0,
            "type": provider._const("ORDER_TYPE_BUY_LIMIT", ORDER_TYPE_BUY_LIMIT),
            "price": limit_px,
            "deviation": 10,
            "magic": SMOKE_MAGIC,
            "comment": "PYMT5_SMOKE_TEST",
            "type_time": provider._const("ORDER_TIME_SPECIFIED", ORDER_TIME_SPECIFIED),
            "type_filling": filling,
            "expiration": int(provider.brt_to_mt5_datetime(exp_dt).timestamp()),
        }

        inv_exp = provider._const("TRADE_RETCODE_INVALID_EXPIRATION", TRADE_RETCODE_INVALID_EXPIRATION)
        done_code = provider._const("TRADE_RETCODE_DONE", TRADE_RETCODE_DONE)
        placed_code = provider._const("TRADE_RETCODE_PLACED", TRADE_RETCODE_PLACED)

        chk = client.order_check(req)
        chk_code = _int_field(chk, "retcode", -1) if chk is not None else -1
        chk_msg = str(_field(chk, "comment", "") or provider.last_error)
        print(f"[CHECK] ORDER_TIME_SPECIFIED -> retcode={chk_code} ({chk_msg})")
        if chk_code == inv_exp:
            req["type_time"] = provider._const("ORDER_TIME_DAY", ORDER_TIME_DAY)
            req.pop("expiration", None)
            chk = client.order_check(req)
            chk_code = _int_field(chk, "retcode", -1) if chk is not None else -1
            chk_msg = str(_field(chk, "comment", "") or provider.last_error)
            print(f"[CHECK] Fallback ORDER_TIME_DAY -> retcode={chk_code} ({chk_msg})")

        chk_ok = chk is not None and chk_code in (0, done_code, placed_code)
        _append_audit(audit_path, mode_lbl, "SMOKE_CHECK_OK" if chk_ok else "REJECTED", chk_ok, resolved, limit_px, None, chk_code, chk_msg)
        if chk is not None:
            print(
                f"[CHECK] Margin={_field(chk, 'margin', 0.0)} | MarginFreeAfter={_field(chk, 'margin_free', 0.0)} | "
                f"type_time_aceito={'DAY' if req['type_time'] == ORDER_TIME_DAY else 'SPECIFIED'}"
            )
        if not chk_ok:
            print("[FALHA] order_check recusado. Nenhuma ordem foi enviada.")
            return 3

        if not args.send_and_cancel:
            print("[OK] Smoke test em modo CHECK_ONLY concluído sem enviar ordem.")
            return 0

        gate_ok, gate_reason = validate_smoke_send_gate(
            trade_mode=trade_mode,
            server=server,
            offset_pts=args.offset_pts,
            allow_real_env=allow_real_env,
            confirm_real_cli=bool(args.confirm_real),
            term_trade_allowed=term_trade,
            acct_trade_allowed=acct_trade,
        )
        if not gate_ok:
            print(f"[BLOQUEADO] {gate_reason}")
            _append_audit(audit_path, mode_lbl, "BLOCKED", False, resolved, limit_px, None, None, gate_reason)
            return 4

        if is_real_or_prd_account(trade_mode, server):
            prompt = f"CONFIRMAÇÃO REAL: digite exatamente '{resolved}' para enviar e cancelar 1 ct BUY_LIMIT @ {limit_px:.0f}: "
            typed = input(prompt).strip().upper()
            if typed != resolved:
                print("[CANCELADO] Confirmação divergente. Nenhuma ordem foi enviada.")
                return 4

        ticket: Optional[int] = None
        try:
            send_res = client.order_send(req)
            snd_code = _int_field(send_res, "retcode", -1) if send_res is not None else -1
            snd_msg = str(_field(send_res, "comment", "") or provider.last_error)
            if snd_code == inv_exp and "expiration" in req:
                req["type_time"] = provider._const("ORDER_TIME_DAY", ORDER_TIME_DAY)
                req.pop("expiration", None)
                send_res = client.order_send(req)
                snd_code = _int_field(send_res, "retcode", -1) if send_res is not None else -1
                snd_msg = str(_field(send_res, "comment", "") or provider.last_error)

            t_raw = _field(send_res, "order", None) if send_res is not None else None
            ticket = int(t_raw) if t_raw else None
            sent_ok = send_res is not None and snd_code in (done_code, placed_code)
            _append_audit(audit_path, mode_lbl, "PENDING_SENT" if sent_ok else "REJECTED", sent_ok, resolved, limit_px, ticket, snd_code, snd_msg)
            print(f"[SEND]  retcode={snd_code} ({snd_msg}) | ticket={ticket}")
            if not sent_ok:
                return 5

            time.sleep(wait_sec)
            active = client.orders_get(symbol=resolved) or ()
            mine = [o for o in active if _int_field(o, "ticket", -1) == ticket or _int_field(o, "magic", -1) == SMOKE_MAGIC]
            for o in mine:
                print(
                    f"[BOOK]  Ordem confirmada: ticket={_field(o, 'ticket')} | magic={_field(o, 'magic')} | "
                    f"price={_field(o, 'price_open')} | type_time={_field(o, 'type_time')} | comment={_field(o, 'comment')!r}"
                )
        finally:
            if ticket is not None:
                rem_req = {
                    "action": provider._const("TRADE_ACTION_REMOVE", TRADE_ACTION_REMOVE),
                    "order": ticket,
                    "symbol": resolved,
                    "magic": SMOKE_MAGIC,
                }
                for attempt in range(1, 4):
                    rem = client.order_send(rem_req)
                    r_code = _int_field(rem, "retcode", -1) if rem is not None else -1
                    r_msg = str(_field(rem, "comment", "") or provider.last_error)
                    r_ok = rem is not None and r_code == done_code
                    _append_audit(audit_path, mode_lbl, "CANCELLED" if r_ok else "REJECTED", r_ok, resolved, limit_px, ticket, r_code, f"attempt={attempt}: {r_msg}")
                    print(f"[CANCEL] tentativa {attempt}: retcode={r_code} ({r_msg})")
                    if r_ok:
                        break
                    time.sleep(0.5)

                rem_orders = [o for o in (client.orders_get(symbol=resolved) or ()) if _int_field(o, "magic", -1) == SMOKE_MAGIC]
                rem_pos = [p for p in (client.positions_get(symbol=resolved) or ()) if _int_field(p, "magic", -1) == SMOKE_MAGIC]
                print(f"[FINAL] Pendentes residual (magic={SMOKE_MAGIC}): {len(rem_orders)} | Posições abertas: {len(rem_pos)}")
                if rem_orders or rem_pos:
                    print("[ALERTA CRÍTICO] Verifique imediatamente o terminal MetaTrader 5 e zere/cancele manualmente!")

        print("[OK] Smoke test concluído.")
        return 0
    finally:
        provider.disconnect()


if __name__ == "__main__":
    raise SystemExit(main())
