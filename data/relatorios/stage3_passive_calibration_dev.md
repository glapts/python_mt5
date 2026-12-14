# Etapa 3 — Calibração Controlada de Absorção Passiva (Somente `DEV`)

- **Gerado em:** 2026-12-10
- **Amostra utilizada:** exclusivamente **`DEV`** (`01, 02, 03, 04 e 07/12/2026` | `10:00:00–12:59:59` | **2.001.329 negócios únicos** | `91.603` negócios com ponta passiva `TIER_1_US`/`UBS`).
- **Isolamento anti-overfitting:** **`HOLDOUT` (`08, 09 e 10/12`) NÃO foi carregado nem consultado (`holdout_touched: false`).**
- **Código de produção alterado:** nenhum.
- **Correção de rigor durante o experimento:** aplicado `copy.copy(cl)` no pré-extrator de scratch após identificar mutação *in-place* do `InstitutionalCluster` em rajadas com upgrade (ex.: `07/12 10:20:59 Goldman BUY 422 → 988 cts`). **Paridade pós-correção: 5/5 cenários `match=True` contra a Etapa 2**, e contagens de fluxo puro idênticas (`TIER_1_US q400 = 5/5`, `TIER_2_GLOBAL q400 = 14/12`). *(Cópia defensiva em `InstitutionalFlowAggregator` entra na lista de higiene da Etapa 4.)*

---

## 1. Parte A — Fluxo Puro `PASSIVE_ABSORBER` (sem zona SMC, dedup 30s, `DEV`)

### 1.1. `TIER_1_US` — **20 de 20 combinações positivas** nas 3 barreiras

| Win (s) | Banda (pts) | `min_qty` | Raw | Dedup 30s | Dias | Máx. Dia % | Méd. 30s | Méd. 180s | Méd. 300s | MFE / MAE 5m | `SL150/400` (W/L/E \| WR \| Exp) | `SL250/400` (W/L/E \| WR \| Exp) | `SL200/300` (W/L/E \| WR \| Exp) |
| ---: | ---: | ---: | ---: | ---: | :---: | ---: | ---: | ---: | ---: | :---: | :---: | :---: | :---: |
| 15 | 30 | 200 | 85 | 51 | 5 | 41,2% | +32,2 | +18,3 | +27,7 | 263 / 187 | 21/30/0 \| 41,2% \| +76,5 | 29/22/0 \| 56,9% \| +119,6 | 28/23/0 \| 54,9% \| +74,5 |
| 15 | 30 | 250 | 47 | 34 | 4 | 44,1% | +23,4 | +2,1 | -15,0 | 279 / 229 | 13/21/0 \| 38,2% \| +60,3 | 17/17/0 \| 50,0% \| +75,0 | 16/18/0 \| 47,1% \| +35,3 |
| **15** | **30** | **300** | 27 | 22 | 4 | 45,5% | +26,4 | +78,2 | +40,9 | 290 / 172 | 11/11/0 \| 50,0% \| +125,0 | **13/9/0 \| 59,1% \| +134,1** | **14/8/0 \| 63,6% \| +118,2** |
| 15 | 30 | 350 | 18 | 14 | 4 | 57,1% | +70,4 | +94,3 | -2,1 | 305 / 176 | 7/7/0 \| 50,0% \| +125,0 | 9/5/0 \| 64,3% \| +167,9 | 9/5/0 \| 64,3% \| +121,4 |
| 15 | 30 | 400 | 5 | 5 | 3 | 40,0% | +145,0 | +142,0 | -37,0 | 359 / 159 | 2/3/0 \| 40,0% \| +70,0 | 2/3/0 \| 40,0% \| +10,0 | 3/2/0 \| 60,0% \| +100,0 |
| 30 | 30 | 200 | 114 | 69 | 5 | 37,7% | +17,6 | +1,7 | -4,7 | 237 / 200 | 23/45/1 \| 33,8% \| +35,6 | 35/33/1 \| 51,5% \| +83,4 | 34/34/1 \| 50,0% \| +49,3 |
| 30 | 30 | 250 | 72 | 48 | 5 | 39,6% | +29,4 | +3,9 | -8,4 | 265 / 220 | 17/31/0 \| 35,4% \| +44,8 | 26/22/0 \| 54,2% \| +102,1 | 21/27/0 \| 43,8% \| +18,8 |
| **30** | **30** | **300** | 44 | 32 | **5** | 43,8% | +6,9 | +67,3 | +47,3 | 288 / 185 | 14/18/0 \| 43,8% \| +90,6 | **22/10/0 \| 68,8% \| +196,9** | **18/14/0 \| 56,2% \| +81,2** |
| **30** | **30** | **350** | 33 | 27 | 4 | 44,4% | +18,9 | +95,7 | +50,6 | 310 / 176 | 11/16/0 \| 40,7% \| +74,1 | **18/9/0 \| 66,7% \| +183,3** | 15/12/0 \| 55,6% \| +77,8 |
| **30** | **30** | **400** | 23 | 20 | 4 | 40,0% | +40,8 | +109,5 | +56,5 | 317 / 169 | 9/11/0 \| 45,0% \| +97,5 | **12/8/0 \| 60,0% \| +140,0** | 11/9/0 \| 55,0% \| +75,0 |
| 30 | 50 | 300 | 61 | 46 | **5** | 39,1% | +22,7 | +47,7 | +36,1 | 284 / 194 | 19/27/0 \| 41,3% \| +77,2 | **28/18/0 \| 60,9% \| +145,7** | 26/20/0 \| 56,5% \| +82,6 |
| 30 | 50 | 400 | 34 | 27 | 4 | 44,4% | +31,7 | +66,5 | +47,8 | 289 / 172 | 10/17/0 \| 37,0% \| +53,7 | 15/12/0 \| 55,6% \| +111,1 | 14/13/0 \| 51,9% \| +59,3 |

### 1.2. `TIER_2_GLOBAL` (`UBS`) — só mostra edge sem zona em `w15 / b30 / q400`

| Win (s) | Banda (pts) | `min_qty` | Raw | Dedup 30s | Dias | Méd. 180s | Méd. 300s | MFE / MAE 5m | `SL150/400` | `SL250/400` | `SL200/300` |
| ---: | ---: | ---: | ---: | ---: | :---: | ---: | ---: | :---: | :---: | :---: | :---: |
| 15 | 30 | 200 | 326 | 280 | 5 | +18,9 | +18,0 | 216 / 196 | 26,7% \| -1,5 | 40,3% \| +13,0 | 41,2% \| +6,5 |
| 15 | 30 | 250 | 133 | 119 | 5 | +14,6 | +21,1 | 214 / 203 | 22,6% \| -23,7 | 38,6% \| +3,9 | 39,7% \| -0,5 |
| 15 | 30 | 300 | 53 | 45 | 5 | +42,3 | +16,8 | 234 / 200 | 22,7% \| -23,1 | 39,5% \| +13,3 | 45,5% \| +28,0 |
| 15 | 30 | 350 | 24 | 22 | 4 | +57,5 | +28,9 | 235 / 178 | 23,8% \| -15,5 | 38,1% \| +0,5 | 47,6% \| +39,1 |
| **15** | **30** | **400** | 14 | 12 | 4 | **+92,9** | **+92,9** | **250 / 162** | 27,3% \| +5,0 | **54,5% \| +100,8** | **63,6% \| +113,3** |
| 30 | 30 | 300 | 167 | 152 | 5 | +5,1 | +14,0 | 209 / 200 | 20,8% \| -34,4 | 36,1% \| -13,8 | 35,6% \| -21,2 |
| 30 | 30 | 400 | 32 | 30 | 4 | +69,3 | +66,5 | 250 / 181 | 17,2% \| -51,3 | 37,9% \| -1,3 | 41,4% \| +8,7 |
| 30 | 50 | 400 | 109 | 104 | 5 | +16,0 | +16,0 | 214 / 198 | 17,6% \| -50,8 | 35,0% \| -19,2 | 34,3% \| -26,8 |

**Leitura de microestrutura:** como `UBS` tem quase 10× o volume de todo o `TIER_1_US` somado, rebaixar `UBS` no tape aberto para `200–350 cts` ou banda `50 pts` dilui o sinal para ruído. Já **`TIER_1_US` exibe um platô sólido em toda a grade**, especialmente em **`min_qty >= 300 cts` com `band = 30 pts`**.

---

## 2. Parte B — Motor `WhaleFlowV2Engine (passive_only=True)` (438 simulações no `DEV`)

### 2.1. Efeitos marginais médios (`INST_ALL`, `str=1`, `RET_SL250`)

- **Proximidade da zona SMC (`proximity_pts`) — `100 pts` venceu em todos os modos:**
  - `git_pd_on`: **`100` = +107 pts (87% pos)** · `150` = +70 (77%) · `200` = +68 (73%).
  - `git_pd_off`: `100` = +187 (93%) · `150` = +188 (100%) · `200` = +158 (97%).
  - `auto_h60_pd_on`: **`100` = +79 pts (63% pos)** · `150` = -34 (50%) · `200` = -107 (20%).
  - *Decisão:* **manter `proximity_pts = 100`.**
- **Lote mínimo `TIER_1_US` (`min_qty_tier1`):**
  - `git_pd_on`: `400` foi o pior (**-66 pts**, 33% pos, fill méd. `2,1`); `300` = **+113 pts** (83% pos, fill `3,4`); `200` = **+108 pts** (93% pos, fill `5,6`).
  - `git_pd_off`: `400` = +54 (78% pos); `300` = **+211 pts** (100% pos); `200` = **+200 pts** (100% pos).
- **Janela passiva (`passive_window_seconds`):**
  - `git_pd_on`: `15s` teve maior expectativa por trade (**+150 pts**, 90% pos) com menos entradas (`2,4` fills/5d); `30s` mais que dobrou a frequência (`5,4` fills/5d) com expectativa positiva (`+47 pts`, 73% pos, total médio `+406` vs. `+303`).
- **Stop curto `SL 150` vs. estrutural `SL 250`:**
  - Em `git_pd_on`, `RET_SL150` ficou **negativo na média** nos 20 pares casados (`-48,7 pts` com `str1` e `-50,3 pts` com `str0`), contra **`+78,1 pts` (`str1`)** e **`+167,6 pts` (`str0`)** em `RET_SL250`. Na absorção passiva, o preço frequentemente oscila 150–190 pts contra a âncora antes da reversão.
- **Ablação `str1` (com `CHoCH 2m + Delta >= 50`) vs. `str0` (sem esperar `CHoCH 2m + Delta`, só `5m sem rompimento`) — 20 pares casados (`band=30`):**
  - `git_pd_on` (`RET_SL250`): `str1` = fill `3,0`, `+78,1 pts/trade` (`+230`) vs. `str0` = fill **`6,2`**, **`+167,6 pts/trade` (`+1.198`)**.
  - `git_pd_off` (`RET_SL250`): `str1` = fill `5,8`, `+184,8 pts/trade` (`+1.116`) vs. `str0` = fill **`9,2`**, **`+190,2 pts/trade` (`+1.885`)**.
  - `auto_h60_pd_on` (`RET_SL250`): `str1` = fill `1,2`, `+41,5 pts/trade` (`MKT -188,8`) vs. `str0` = fill `6,0`, `+6,5 pts/trade` (`MKT +5,5`).

---

## 3. Shortlist Enxuta para a Etapa 4 (Fixada Antes de Abrir o `HOLDOUT`)

*(Em `git_pd_on`, `2026-12-01` tem `pd_ok_pct = 0,0%`, portanto **4 dias** é 100% dos pregões elegíveis; em `git_pd_off`, o máximo é **5 dias**.)*

| ID | Configuração (`prox = 100`) | Papel / Tese | `git_pd_on` — `RET_SL250` (`MKT_SL250`) | `git_pd_off` — `RET_SL250` (`MKT_SL250`) | `auto_h60_pd_on` — `RET_SL250` |
| :---: | :--- | :--- | :--- | :--- | :--- |
| **`C0`** | `INST \| w15 \| b30 \| q400/400 \| str1` | **Baseline atual** | `1/1 (1d) 0/0/1 \| +60` (`+45`) | `3/3 (2d) 1/1/1 50% \| +215` (`+195`) | `0/1 \| 0` |
| **`C1`** | `INST \| w15 \| b30 \| q300/400 \| str1` | Assimétrico conservador (espelha Parte A) | `2/2 (2d) 1/0/1 100% \| +460` (`+445`) | `4/4 (3d) 2/1/1 67% \| +610` (`+595`) | `0/1 \| 0` |
| **`C2`** | `INST \| w30 \| b30 \| q300/400 \| str1` | Assimétrico equilibrado (janela 30s) | `3/4 (3d) 1/1/1 50% \| +210` (`+195`) | `5/7 (4d) 3/1/1 75% \| +1.010` (`+345`) | `0/1 \| 0` |
| **`C3`** | `INST \| w30 \| b50 \| q200/300 \| str1` | Maior frequência (positivo nos 3 modos) | `7/11 (4d) 4/2/1 67% \| +1.160` (`+1.530`) | `11/18 (5d) 7/3/1 70% \| +2.130` (`+1.830`) | `5/9 (4d) 2/3/0 40% \| +50` |
| **`C4`** | `INST \| w30 \| b30 \| q300/400 \| str0` | Ablação sem atraso `CHoCH 2m + Delta` | `5/6 (3d) 3/1/1 75% \| +1.015` (`+1.010`) | `7/9 (4d) 5/1/1 83% \| +1.825` (`+1.810`) | `2/2 (2d) 1/1/0 50% \| +150` |
| **`C5`** | `T1 \| w30 \| b30 \| q300 \| str1` | Somente `TIER_1_US` passivo (sem `UBS`) | `1/2 (1d) 1/0/0 100% \| +400` (`+400`) | `2/4 (2d) 2/0/0 100% \| +800` (`+150`) | `0/0 \| 0` |

*(Mais o `V2_ALL_RETEST` / `V2_ALL_MARKET` da Etapa 2 como referência paralela na Etapa 4.)*
