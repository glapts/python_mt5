"""Teste rápido de avaliação ao vivo utilizando o feed nativo do MetaTrader 5."""

import time

from core.engine import WinAnalysisAssistant
from feeds.mt5_feed import MT5MarketFeed

feed = MT5MarketFeed()
assistant = WinAnalysisAssistant(feed=feed, symbol="WIN", mode="FIXO")
if not assistant.start():
    print(f"[ERRO MT5] {feed.health.error_message}")
    raise SystemExit(1)

print("Aguardando 2 segundos para o MetaTrader 5 processar...")
time.sleep(2.0)

alert = assistant.evaluate_now()
print("\n" + alert)

assistant.stop()
