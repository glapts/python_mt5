# Estudo de Hipóteses Estruturais — 47 Pregões Reais (Out + Nov IS vs. Dez OOS)

- **Splits:** `OCT` (`21` pregões) + `NOV` (`19` pregões) = **`IS` (`40` pregões)** | `DEC` = **`OOS` (`7` pregões)**
- **Custos:** Todos os valores `Líq B3` já descontam Spread L1 real + **`3,0 pts/trade`** (R$ 0,60/ct); `Stress` desconta **`8,0 pts/trade`** (+1 tick extra).

| Hipótese | OCT Líq | NOV Líq | IS (40d) Tr / WR / Líq B3 / PF / Stress | OOS DEC (7d) Tr / WR / Líq B3 / PF / Stress | 3 Meses Positivos? |
| --- | ---: | ---: | :---: | :---: | :---: |
| `H00_BASELINE_FASE1 (TP175)` | +289 | -5070 | 192 / 34.9% / **-4781** / 0.70 / -5741 | 44 / 38.6% / **-697** / 0.80 / -917 | NAO |
| `H01_TEND_MAX350 (corta 350-600)` | +774 | -4778 | 158 / 34.8% / **-4004** / 0.70 / -4794 | 30 / 43.3% / **+30** / 1.01 / -120 | NAO |
| `H02_TEND_MAX250 (corta >250)` | +705 | -4278 | 126 / 33.3% / **-3573** / 0.67 / -4203 | 18 / 50.0% / **+271** / 1.22 / +181 | NAO |
| `H03_SEM_FVG60M (remove ima 60m)` | +1972 | -3371 | 133 / 39.9% / **-1399** / 0.87 / -2064 | 40 / 40.0% / **-320** / 0.89 / -520 | NAO |
| `H04_TEND_MAX350 + SEM_FVG60M` | +1487 | -3153 | 112 / 38.4% / **-1666** / 0.81 / -2226 | 29 / 44.8% / **+178** / 1.09 / +33 | NAO |
| `H05_APENAS_SEM_HTF_NONE (TEND <=350 limpo)` | +1133 | -1090 | 49 / 42.9% / **+43** / 1.01 / -202 | 13 / 53.9% / **+326** / 1.38 / +261 | IS+OOS |
| `H06_SEM_HTF_NONE + RETORNO_VWAP` | +1609 | -1633 | 88 / 42.0% / **-24** / 1.00 / -464 | 16 / 56.2% / **+577** / 1.62 / +497 | NAO |
| `H07_VWAP_SUSTAINED>=10m` | -28 | -1792 | 145 / 38.6% / **-1820** / 0.84 / -2545 | 37 / 40.5% / **-261** / 0.91 / -446 | NAO |
| `H08_VWAP_SUSTAINED>=20m` | +200 | -1058 | 126 / 40.5% / **-858** / 0.91 / -1488 | 34 / 41.2% / **-32** / 0.99 / -202 | NAO |
| `H09_VWAP_FLIPS30M<=2 (anti-lateral)` | +809 | -1142 | 141 / 41.8% / **-333** / 0.97 / -1038 | 35 / 37.1% / **-645** / 0.77 / -820 | NAO |
| `H10_VWAP_SLOPE15M_ALINHADO` | -300 | -3011 | 162 / 36.4% / **-3311** / 0.75 / -4121 | 40 / 40.0% / **-410** / 0.87 / -610 | NAO |
| `H11_DELTA_M1_ALINHADO (agressao B3)` | -29 | -4732 | 152 / 33.5% / **-4761** / 0.65 / -5521 | 32 / 40.6% / **-476** / 0.82 / -636 | NAO |
| `H12_TEND_BAND_80_350 (fora miolo 0-80)` | +524 | -2912 | 136 / 37.5% / **-2388** / 0.78 / -3068 | 27 / 40.7% / **-146** / 0.93 / -281 | NAO |
| `H13_APOS11H30 + TEND_MAX350 + SEM_FVG60M` | +1976 | -1898 | 84 / 42.9% / **+78** / 1.01 / -342 | 19 / 47.4% / **+398** / 1.35 / +303 | IS+OOS |
| `H14_APOS11H30 + SEM_HTF_OU_RETORNO` | +1782 | -1695 | 76 / 42.1% / **+87** / 1.02 / -293 | 9 / 55.6% / **+368** / 1.77 / +323 | IS+OOS |
| `H15_APOS10H00 + SEM_HTF_OU_RETORNO` | +1782 | -1637 | 80 / 42.5% / **+145** / 1.03 / -255 | 12 / 58.3% / **+549** / 1.89 / +489 | IS+OOS |
| `H16_BASELINE + TP250` | +924 | -4198 | 183 / 30.1% / **-3274** / 0.80 / -4189 | 42 / 35.7% / **+104** / 1.03 / -106 | NAO |
| `H17_BASELINE + TP300` | +1499 | -4204 | 180 / 27.2% / **-2705** / 0.84 / -3605 | 41 / 34.1% / **+512** / 1.14 / +307 | NAO |
| `H18_BASELINE + RR_25` | +1269 | -3977 | 181 / 28.7% / **-2708** / 0.84 / -3613 | 39 / 33.3% / **+193** / 1.06 / -2 | NAO |
| `H19_APOS11H30 + TP250` | +919 | -1886 | 144 / 32.6% / **-967** / 0.92 / -1687 | 28 / 39.3% / **+716** / 1.36 / +576 | NAO |
| `H20_APOS11H30 + TP300` | +1804 | -1895 | 142 / 30.3% / **-91** / 0.99 / -801 | 27 / 37.0% / **+924** / 1.46 / +789 | NAO |
| `H21_APOS11H30 + RR_25` | +1534 | -1803 | 143 / 32.2% / **-269** / 0.98 / -984 | 25 / 36.0% / **+465** / 1.24 / +340 | NAO |
| `H22_SEM_HTF_OU_RETORNO + TP250` | +2425 | -1160 | 85 / 37.6% / **+1265** / 1.19 / +840 | 14 / 57.1% / **+1168** / 2.50 / +1098 | IS+OOS |
| `H23_SEM_HTF_OU_RETORNO + TP300` | +3175 | -674 | 83 / 37.4% / **+2501** / 1.39 / +2086 | 14 / 57.1% / **+1568** / 3.02 / +1498 | IS+OOS |
| `H24_SEM_HTF_OU_RETORNO + RR_25` | +2625 | -644 | 83 / 37.4% / **+1981** / 1.31 / +1566 | 14 / 57.1% / **+1618** / 3.08 / +1548 | IS+OOS |
| `H25_APOS10H00 + SEM_HTF_OU_RETORNO + TP250` | +2598 | -1389 | 77 / 37.7% / **+1209** / 1.21 / +824 | 12 / 58.3% / **+1074** / 2.73 / +1014 | IS+OOS |
| `H26_APOS11H30 + SEM_HTF_OU_RETORNO + TP250` | +2598 | -1597 | 73 / 37.0% / **+1001** / 1.18 / +636 | 9 / 55.6% / **+743** / 2.56 / +698 | IS+OOS |
| `H27_APOS11H30 + SEM_HTF_OU_RETORNO + TP300` | +3348 | -1064 | 72 / 37.5% / **+2284** / 1.42 / +1924 | 9 / 55.6% / **+993** / 3.08 / +948 | IS+OOS |
| `H28_APOS11H30 + SEM_HTF_OU_RETORNO + RR_25` | +2798 | -1119 | 72 / 37.5% / **+1679** / 1.31 / +1319 | 9 / 55.6% / **+963** / 3.02 / +918 | IS+OOS |
| `H29_APOS11H30 + SEM_FVG60M + TEND_MAX350 + TP250` | +3432 | -1387 | 80 / 41.2% / **+2045** / 1.34 / +1645 | 19 / 47.4% / **+1073** / 1.95 / +978 | IS+OOS |
| `H30_APOS11H30 + SEM_FVG60M + TEND_MAX350 + TP300` | +4432 | -1194 | 79 / 40.5% / **+3238** / 1.54 / +2843 | 19 / 47.4% / **+1523** / 2.35 / +1428 | IS+OOS |
| `H31_APOS11H30 + SEM_FVG60M + TEND_MAX350 + RR_25` | +4317 | -1300 | 81 / 42.0% / **+3017** / 1.51 / +2612 | 17 / 47.1% / **+1104** / 2.09 / +1019 | IS+OOS |
| `H32_RETORNO_VWAP + TP175` | +476 | -543 | 39 / 41.0% / **-67** / 0.98 / -262 | 3 / 66.7% / **+251** / 4.02 / +236 | NAO |
| `H33_RETORNO_VWAP + TP250` | +661 | -593 | 39 / 33.3% / **+68** / 1.02 / -127 | 3 / 66.7% / **+401** / 5.83 / +386 | IS+OOS |
| `H34_RETORNO_VWAP + TP300` | +961 | -310 | 38 / 34.2% / **+651** / 1.22 / +461 | 3 / 66.7% / **+501** / 7.04 / +486 | IS+OOS |
| `H35_RETORNO_VWAP + TP350` | +756 | +93 | 37 / 32.4% / **+849** / 1.28 / +664 | 3 / 66.7% / **+601** / 8.24 / +586 | SIM (3/3) |
| `H36_RETORNO_VWAP + RR_25` | +576 | -173 | 39 / 33.3% / **+403** / 1.13 / +208 | 3 / 66.7% / **+471** / 6.67 / +456 | IS+OOS |
| `H37_RETORNO_VWAP + TP250_BE120` | +911 | -1003 | 39 / 25.6% / **-92** / 0.96 / -287 | 3 / 33.3% / **+226** / 15.12 / +211 | NAO |
| `H38_APOS10H + SEM_HTF_OU_RET + FLIPS<=2 + TP250` | +2015 | -297 | 59 / 40.7% / **+1718** / 1.42 / +1423 | 9 / 55.6% / **+748** / 2.62 / +703 | IS+OOS |
| `H39_APOS10H + SEM_HTF_OU_RET + SUST>=10 + TP250` | +1373 | -347 | 58 / 37.9% / **+1026** / 1.24 / +736 | 10 / 60.0% / **+985** / 3.13 / +935 | IS+OOS |
| `H40_APOS10H + SEM_HTF_OU_RET + COOL2S30 + TP250` | +2598 | -898 | 70 / 40.0% / **+1700** / 1.33 / +1350 | 12 / 58.3% / **+1074** / 2.73 / +1014 | IS+OOS |
| `H41_APOS10H + SEM_FVG60 + TEND<=350 + SUST>=10 + TP250` | +2345 | +485 | 60 / 46.7% / **+2830** / 1.70 / +2530 | 22 / 45.5% / **+1039** / 1.75 / +929 | SIM (3/3) |

## Hipóteses Positivas Líquidas em AMBOS IS (40d) e OOS (7d): `22` de `42`

- **`H30_APOS11H30 + SEM_FVG60M + TEND_MAX350 + TP300`**: ALL `47d` = `98` trades, WR `41.8%`, Líq B3 **`+4761 pts`** (PF `1.67`, MaxDD `2348`, R$ `+4,761.00` em 5 cts) | Stress `-8 pts`: **`+4271 pts`** (OCT `+4432` / NOV `-1194` / DEC `+1523`)
- **`H31_APOS11H30 + SEM_FVG60M + TEND_MAX350 + RR_25`**: ALL `47d` = `98` trades, WR `42.9%`, Líq B3 **`+4121 pts`** (PF `1.59`, MaxDD `2446`, R$ `+4,121.00` em 5 cts) | Stress `-8 pts`: **`+3631 pts`** (OCT `+4317` / NOV `-1300` / DEC `+1104`)
- **`H23_SEM_HTF_OU_RETORNO + TP300`**: ALL `47d` = `97` trades, WR `40.2%`, Líq B3 **`+4069 pts`** (PF `1.57`, MaxDD `2683`, R$ `+4,069.00` em 5 cts) | Stress `-8 pts`: **`+3584 pts`** (OCT `+3175` / NOV `-674` / DEC `+1568`)
- **`H41_APOS10H + SEM_FVG60 + TEND<=350 + SUST>=10 + TP250`**: ALL `47d` = `82` trades, WR `46.3%`, Líq B3 **`+3869 pts`** (PF `1.72`, MaxDD `876`, R$ `+3,869.00` em 5 cts) | Stress `-8 pts`: **`+3459 pts`** (OCT `+2345` / NOV `+485` / DEC `+1039`)
- **`H24_SEM_HTF_OU_RETORNO + RR_25`**: ALL `47d` = `97` trades, WR `40.2%`, Líq B3 **`+3599 pts`** (PF `1.50`, MaxDD `2698`, R$ `+3,599.00` em 5 cts) | Stress `-8 pts`: **`+3114 pts`** (OCT `+2625` / NOV `-644` / DEC `+1618`)
- **`H27_APOS11H30 + SEM_HTF_OU_RETORNO + TP300`**: ALL `47d` = `81` trades, WR `39.5%`, Líq B3 **`+3277 pts`** (PF `1.55`, MaxDD `2566`, R$ `+3,277.00` em 5 cts) | Stress `-8 pts`: **`+2872 pts`** (OCT `+3348` / NOV `-1064` / DEC `+993`)
- **`H29_APOS11H30 + SEM_FVG60M + TEND_MAX350 + TP250`**: ALL `47d` = `99` trades, WR `42.4%`, Líq B3 **`+3118 pts`** (PF `1.44`, MaxDD `2548`, R$ `+3,118.00` em 5 cts) | Stress `-8 pts`: **`+2623 pts`** (OCT `+3432` / NOV `-1387` / DEC `+1073`)
- **`H40_APOS10H + SEM_HTF_OU_RET + COOL2S30 + TP250`**: ALL `47d` = `82` trades, WR `42.7%`, Líq B3 **`+2774 pts`** (PF `1.48`, MaxDD `2219`, R$ `+2,774.00` em 5 cts) | Stress `-8 pts`: **`+2364 pts`** (OCT `+2598` / NOV `-898` / DEC `+1074`)
- **`H28_APOS11H30 + SEM_HTF_OU_RETORNO + RR_25`**: ALL `47d` = `81` trades, WR `39.5%`, Líq B3 **`+2642 pts`** (PF `1.44`, MaxDD `2581`, R$ `+2,642.00` em 5 cts) | Stress `-8 pts`: **`+2237 pts`** (OCT `+2798` / NOV `-1119` / DEC `+963`)
- **`H38_APOS10H + SEM_HTF_OU_RET + FLIPS<=2 + TP250`**: ALL `47d` = `68` trades, WR `42.6%`, Líq B3 **`+2466 pts`** (PF `1.54`, MaxDD `1412`, R$ `+2,466.00` em 5 cts) | Stress `-8 pts`: **`+2126 pts`** (OCT `+2015` / NOV `-297` / DEC `+748`)
- **`H22_SEM_HTF_OU_RETORNO + TP250`**: ALL `47d` = `99` trades, WR `40.4%`, Líq B3 **`+2433 pts`** (PF `1.33`, MaxDD `2883`, R$ `+2,433.00` em 5 cts) | Stress `-8 pts`: **`+1938 pts`** (OCT `+2425` / NOV `-1160` / DEC `+1168`)
- **`H25_APOS10H00 + SEM_HTF_OU_RETORNO + TP250`**: ALL `47d` = `89` trades, WR `40.5%`, Líq B3 **`+2283 pts`** (PF `1.35`, MaxDD `2751`, R$ `+2,283.00` em 5 cts) | Stress `-8 pts`: **`+1838 pts`** (OCT `+2598` / NOV `-1389` / DEC `+1074`)
- **`H39_APOS10H + SEM_HTF_OU_RET + SUST>=10 + TP250`**: ALL `47d` = `68` trades, WR `41.2%`, Líq B3 **`+2011 pts`** (PF `1.42`, MaxDD `1467`, R$ `+2,011.00` em 5 cts) | Stress `-8 pts`: **`+1671 pts`** (OCT `+1373` / NOV `-347` / DEC `+985`)
- **`H26_APOS11H30 + SEM_HTF_OU_RETORNO + TP250`**: ALL `47d` = `82` trades, WR `39.0%`, Líq B3 **`+1744 pts`** (PF `1.29`, MaxDD `2717`, R$ `+1,744.00` em 5 cts) | Stress `-8 pts`: **`+1334 pts`** (OCT `+2598` / NOV `-1597` / DEC `+743`)
- **`H35_RETORNO_VWAP + TP350`**: ALL `47d` = `40` trades, WR `35.0%`, Líq B3 **`+1450 pts`** (PF `1.47`, MaxDD `1172`, R$ `+1,450.00` em 5 cts) | Stress `-8 pts`: **`+1250 pts`** (OCT `+756` / NOV `+93` / DEC `+601`)
- **`H34_RETORNO_VWAP + TP300`**: ALL `47d` = `41` trades, WR `36.6%`, Líq B3 **`+1152 pts`** (PF `1.38`, MaxDD `1172`, R$ `+1,152.00` em 5 cts) | Stress `-8 pts`: **`+947 pts`** (OCT `+961` / NOV `-310` / DEC `+501`)
- **`H36_RETORNO_VWAP + RR_25`**: ALL `47d` = `42` trades, WR `35.7%`, Líq B3 **`+874 pts`** (PF `1.27`, MaxDD `1172`, R$ `+874.00` em 5 cts) | Stress `-8 pts`: **`+664 pts`** (OCT `+576` / NOV `-173` / DEC `+471`)
- **`H15_APOS10H00 + SEM_HTF_OU_RETORNO`**: ALL `47d` = `92` trades, WR `44.6%`, Líq B3 **`+694 pts`** (PF `1.11`, MaxDD `2772`, R$ `+694.00` em 5 cts) | Stress `-8 pts`: **`+234 pts`** (OCT `+1782` / NOV `-1637` / DEC `+549`)
- **`H13_APOS11H30 + TEND_MAX350 + SEM_FVG60M`**: ALL `47d` = `103` trades, WR `43.7%`, Líq B3 **`+476 pts`** (PF `1.07`, MaxDD `2484`, R$ `+476.00` em 5 cts) | Stress `-8 pts`: **`-39 pts`** (OCT `+1976` / NOV `-1898` / DEC `+398`)
- **`H33_RETORNO_VWAP + TP250`**: ALL `47d` = `42` trades, WR `35.7%`, Líq B3 **`+469 pts`** (PF `1.15`, MaxDD `1223`, R$ `+469.00` em 5 cts) | Stress `-8 pts`: **`+259 pts`** (OCT `+661` / NOV `-593` / DEC `+401`)
- **`H14_APOS11H30 + SEM_HTF_OU_RETORNO`**: ALL `47d` = `85` trades, WR `43.5%`, Líq B3 **`+455 pts`** (PF `1.08`, MaxDD `2663`, R$ `+455.00` em 5 cts) | Stress `-8 pts`: **`+30 pts`** (OCT `+1782` / NOV `-1695` / DEC `+368`)
- **`H05_APENAS_SEM_HTF_NONE (TEND <=350 limpo)`**: ALL `47d` = `62` trades, WR `45.2%`, Líq B3 **`+369 pts`** (PF `1.08`, MaxDD `1842`, R$ `+369.00` em 5 cts) | Stress `-8 pts`: **`+59 pts`** (OCT `+1133` / NOV `-1090` / DEC `+326`)
