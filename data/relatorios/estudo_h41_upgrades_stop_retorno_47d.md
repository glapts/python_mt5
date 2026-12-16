# Estudo Quantitativo — Upgrades Estruturais do H41 (Stop Adaptativo, 1-Candle SL e Retorno Extremo)

- **Data:** `2026-12-15`
- **Amostra:** `47` pregões reais B3 (`21` Out/2026 + `19` Nov/2026 = **`40` IS** | `7` Dez/2026 `04/12–14/12` = **`7` OOS**), `~263,7M` de ticks reais com L1 `Bid`/`Ask` e saída cronológica tick-a-tick.
- **Custos:** `Líq B3` desconta Spread L1 real + **`3,0 pts/trade`** (`R$ 0,60/ct`); `Stress` desconta **`8,0 pts/trade`** (`+1 tick` extra).
- **Base de controle:** `H41` (`10:00–17:00`, `TEND <= 350 pts`, `SEM FVG_60M`, `VWAP_SUST >= 10m`).

## 1. Diagnóstico do Gargalo de Amostra do H41 Atual (`SL <= 150`)

- No `H41` atual (`82` trades em `47` pregões = `1,74 trade/dia`):
  - **Manhã `10h–12h59`:** apenas **`11` trades em `47` pregões** (`10h: 6`, `11h: 3`, `12h: 2` — **`13,4%`** da amostra).
  - **Tarde `13h–16h59`:** **`71` trades** (`13h: 11`, `14h: 19`, `15h: 15`, `16h: 26` — **`86,6%`** da amostra).
  - Em **`80,9%`** dos pregões (`38/47`), o H41 ficou com **zero trades entre `10:00` e `13:10`**; em **`34,0%`** (`16/47`), ficou com **zero trades o dia inteiro**.
- **Causa raiz:** com o stop estrutural de 2 candles (`max(H_t, H_{t-1}) + 20`), o teto fixo de `150 pts` exige amplitude `<= 130 pts` (`0,079%` do WIN a `164.000`). Entre `10h` e `12h59`, apenas **`6,8%–12,8%`** dos sinais atendem `SL <= 150 pts` (contra `41%–55%` à tarde).

## 2. Comparativo Completo — 17 Variantes nos 47 Pregões Reais

| # | Variante | Trades (`/dia`) | Manhã `10h–12h` | `0 tr` dia / manhã | WR% | Líq B3 (pts) | PF | MaxDD | Stress `-8 pts` | OCT / NOV / DEC (OOS) | 3/3? | Retorno |
| ---: | --- | ---: | ---: | :---: | ---: | ---: | ---: | ---: | ---: | :---: | :---: | ---: |
| 01 | **H41 Atual (`2-bar SL<=150, TP250`)** | `82` (`1,74`) | `11` | `16` / `38` | `46,3%` | `+3.869` | `1,72` | `876` | `+3.459` | `+2345 / +485 / +1039` | **SIM** | `21` |
| 02 | `2-bar SL<=200, TP250` | `122` (`2,60`) | `30` | `11` / `25` | `45,9%` | `+4.124` | `1,43` | `1.038` | `+3.514` | `+2117 / +704 / +1303` | **SIM** | `38` |
| 03 | `2-bar SL<=200, TP300` | `120` (`2,55`) | `29` | `11` / `25` | `42,5%` | `+4.940` | `1,49` | `1.173` | `+4.340` | `+2967 / +237 / +1736` | **SIM** | `38` |
| 04 | `2-bar SL<=200, RR 2.0` | `124` (`2,64`) | `29` | `11` / `25` | `43,5%` | `+3.358` | `1,32` | `1.533` | `+2.738` | `+2419 / -272 / +1211` | NÃO | `37` |
| 05 | **`2-bar SL<=200(10–13h)/150(13–17h), TP250`** | `101` (`2,15`) | `30` | `11` / `25` | **`47,5%`** | `+4.632` | `1,65` | `1.038` | `+4.127` | `+2819 / +854 / +959` | **SIM** | `27` |
| 06 | **`2-bar SL<=200(10–13h)/150(13–17h), TP300`** | **`98`** (`2,09`) | **`29`** | `11` / `25` | `45,9%` | **`+6.016`** | **`1,86`** | **`914`** | **`+5.526`** | **`+3669 / +620 / +1727`** | **SIM** | `26` |
| 07 | `1-bar SL<=150, TP250` | `112` (`2,38`) | `21` | `13` / `34` | `43,8%` | `+4.459` | `1,59` | `883` | `+3.899` | `+2639 / +610 / +1210` | **SIM** | `37` |
| 08 | `1-bar SL<=150, TP300` | `107` (`2,28`) | `20` | `13` / `34` | `38,3%` | `+4.129` | `1,53` | `1.133` | `+3.594` | `+2922 / -94 / +1301` | NÃO | `34` |
| 09 | `1-bar SL<=180, TP250` | `132` (`2,81`) | `31` | `11` / `27` | `43,9%` | `+4.639` | `1,49` | `1.187` | `+3.979` | `+2530 / +199 / +1910` | **SIM** | `46` |
| 10 | `1-bar SL<=180, TP300` | `127` (`2,70`) | `30` | `11` / `27` | `38,6%` | `+4.224` | `1,42` | `1.240` | `+3.589` | `+2863 / -305 / +1666` | NÃO | `43` |
| 11 | `1-bar SL<=180, RR 2.0` | `136` (`2,89`) | `31` | `11` / `27` | `44,9%` | `+4.402` | `1,45` | `1.074` | `+3.722` | `+3032 / +135 / +1235` | **SIM** | `46` |
| 12 | `H41(150/250) + RetExt>=2.5σ sem HTF` | `82` (`1,74`) | `11` | `16` / `38` | `46,3%` | `+3.869` | `1,72` | `876` | `+3.459` | `+2345 / +485 / +1039` | **SIM** | `21` |
| 13 | `2-bar(200/300) + RetExt>=2.5σ sem HTF` | `120` (`2,55`) | `29` | `11` / `25` | `42,5%` | `+4.940` | `1,49` | `1.173` | `+4.340` | `+2967 / +237 / +1736` | **SIM** | `38` |
| 14 | `2-bar(200/300) + Ret>=600&2σ sem HTF` | `123` (`2,62`) | `29` | `11` / `25` | `43,1%` | `+5.406` | `1,53` | `992` | `+4.791` | `+2967 / +703 / +1736` | **SIM** | `41` |
| 15 | `2-bar(200/300) + Ret sem HTF` (qualquer) | `165` (`3,51`) | `36` | `7` / `23` | `38,8%` | `+3.830` | `1,26` | `1.556` | `+3.005` | `+2910 / -705 / +1625` | NÃO | `83` |
| 16 | `1-bar(150/250) + RetExt>=2.5σ sem HTF` | `112` (`2,38`) | `21` | `13` / `34` | `43,8%` | `+4.459` | `1,59` | `883` | `+3.899` | `+2639 / +610 / +1210` | **SIM** | `37` |
| 17 | `1-bar(180/300) + RetExt>=2.5σ sem HTF` | `127` (`2,70`) | `30` | `11` / `27` | `38,6%` | `+4.224` | `1,42` | `1.240` | `+3.589` | `+2863 / -305 / +1666` | NÃO | `43` |

## 3. Conclusões Objetivas e Recomendação

1. **Vencedor absoluto (`#06` — Stop Adaptativo por Regime de Volatilidade B3: `SL <= 200` das `10:00–13:00` / `SL <= 150` das `13:00–17:00` + `TP 300`):**
   - **Lucro Líq B3:** **`+6.016 pts`** (`+55,5%` vs. H41 atual `+3.869 pts`; `R$ +6.016,00` em 5 cts).
   - **Profit Factor:** **`1,86`** (melhor que o H41 atual `1,72`), **MaxDD `914 pts`** (praticamente empatado com `876 pts`) e **Stress `-8 pts`: `+5.526 pts`** (`+59,8%`).
   - **Consistência 3/3 meses:** Outubro `+3.669` / Novembro `+620` / Dezembro OOS **`+1.727`** (`+66,2%` no OOS).
   - **Amostra matinal (`10h–12h`):** salta de `11` para **`29` trades (`2,6×`)**, preservando o rigor `SL <= 150` à tarde quando a volatilidade M1 cai.
   - **Alternativa mais conservadora (`#05`, mantendo `TP 250`):** `101` trades, maior WR (`47,5%`), `+4.632 pts` (`PF 1,65`), Novembro ainda mais forte (`+854 pts`).
2. **Stop de 1 candle (`#07` `1-bar SL<=150, TP250`):** melhora sobre o H41 atual (`112` tr, `+4.459 pts`, `PF 1,59`), mas sofre mais violinadas e perde claramente para o stop adaptativo 2-bar (`#06`).
3. **`RETORNO_VWAP` sem HTF:**
   - Remover HTF indiscriminadamente (`#15`) **quebra Novembro (`-705 pts`, PF `1,26`)** — manter confluência HTF obrigatória no Retorno.
   - Liberar apenas `>= 2,5σ` (`#12`/`#13`) não gerou trades adicionais relevantes (amostra quase zero); `>= 600 pts & >= 2σ` (`#14`) adicionou apenas `3` trades em 47 dias (insuficiente para promover sem mais dados).
