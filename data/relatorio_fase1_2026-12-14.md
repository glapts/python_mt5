# Relatório Pós-Pregão — Fase 1 (WIN MT5 + VWAP/SMC + Shadow RTD)

- **Fonte:** `data\fase1_vwap_smc_sinais.csv`
- **Sinais registrados:** `270` | **Executados encerrados:** `50` | **Skip Stop Estirado:** `19` | **Skip Zona Proibida:** `201`

## 1. Desempenho Global (Executados a Mercado)

| Trades | Wins / Losses | Taxa de Acerto | Total (pts) | Expectativa (pts) | Fator de Lucro | Max DD (pts) | MFE Médio | MAE Médio | Latência Média / P95 |
| ---: | :---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :---: |
| 50 | 14W / 36L | 28.00% | -450.0 | -9.00 | 0.85 | 1140.0 | 88.0 | 70.8 | 17.5ms / 38.4ms |

## 2. Comparativo `TENDENCIA_VWAP` vs. `RETORNO_VWAP`

| Setup | Trades | WR% | Total (pts) | Expectativa (pts) | Fator de Lucro | MFE Médio | MAE Médio |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `TENDENCIA_VWAP` | 45 | 26.67% | -610.0 | -13.56 | 0.78 | 83.8 | 73.7 |
| `RETORNO_VWAP` | 5 | 40.00% | +160.0 | +32.00 | 1.86 | 126.0 | 45.0 |

## 3. Quebra por Faixa Horária (Amostra sem Viés)

| Faixa Horária | Trades | WR% | Total (pts) | Expectativa (pts) | Fator de Lucro |
| --- | ---: | ---: | ---: | ---: | ---: |
| `09:00-10:00` | 3 | 0.00% | -315.0 | -105.00 | 0.00 |
| `10:00-11:30` | 11 | 9.09% | -665.0 | -60.45 | 0.23 |
| `11:30-14:00` | 23 | 34.78% | +160.0 | +6.96 | 1.13 |
| `14:00-17:00` | 13 | 38.46% | +370.0 | +28.46 | 1.74 |
| `OUTROS` | 0 | 0.00% | +0.0 | +0.00 | 0.00 |

## 4. Simulação de Controles de Risco Diário

| Regra Simulada | Trades | WR% | Total (pts) | Expectativa (pts) | Fator de Lucro | Max DD (pts) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `SEM_TRAVA_BASELINE` | 50 | 28.00% | -450.0 | -9.00 | 0.85 | 1140.0 |
| `DD_DIARIO_-450PTS (-3R)` | 5 | 0.00% | -555.0 | -111.00 | 0.00 | 555.0 |
| `COOLDOWN_2_STOPS_30M` | 25 | 28.00% | -310.0 | -12.40 | 0.80 | 780.0 |
| `COOLDOWN_2_STOPS_45M` | 20 | 25.00% | -280.0 | -14.00 | 0.76 | 475.0 |
| `COOLDOWN_3_STOPS_30M` | 32 | 25.00% | -405.0 | -12.66 | 0.78 | 775.0 |
| `COOLDOWN_3_STOPS_45M` | 25 | 28.00% | -95.0 | -3.80 | 0.93 | 510.0 |

## 5. Simulação do Filtro de Veto Profit RTD (Modo Sombra)

| Alinhamento RTD | Trades | WR% | Total (pts) | Expectativa (pts) | Fator de Lucro |
| --- | ---: | ---: | ---: | ---: | ---: |
| `A_FAVOR` | 21 | 33.33% | +175.0 | +8.33 | 1.17 |
| `NEUTRO_OU_OFFLINE` | 24 | 20.83% | -785.0 | -32.71 | 0.54 |
| `CONTRA` | 5 | 40.00% | +160.0 | +32.00 | 1.86 |
| `SIM_VETO_CONTRA_ATIVO` | 45 | 26.67% | -610.0 | -13.56 | 0.78 |

## 6. Desempenho do `shadow_limite_2m` (Sinais com Stop > 150 pts)

| Total Stop Estirado | PREENCHIDO_TP | PREENCHIDO_SL | EXPIRADO_2M | INVALIDADO_100PTS | Fill Rate | WR Preenchidos | Total (pts) | Expectativa (pts) |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 19 | 2 | 4 | 5 | 8 | 31.58% | 33.33% | -145.0 | -24.17 |
