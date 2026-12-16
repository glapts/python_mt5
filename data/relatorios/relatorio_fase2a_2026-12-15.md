# Relatório Pós-Pregão — Fase 1 (WIN MT5 + VWAP/SMC + Shadow RTD)

- **Fonte:** `data\fase2a_h41_sinais.csv`
- **Sinais registrados:** `70` | **Executados encerrados:** `5` | **Skip Stop Estirado:** `4` | **Skip Zona Proibida:** `61`

## 1. Desempenho Global (Executados a Mercado)

| Trades | Wins / Losses | Taxa de Acerto | Total (pts) | Expectativa (pts) | Fator de Lucro | Max DD (pts) | MFE Médio | MAE Médio | Latência Média / P95 |
| ---: | :---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :---: |
| 5 | 1W / 4L | 20.00% | -165.0 | -33.00 | 0.60 | 415.0 | 77.0 | 96.0 | 16.4ms / 41.5ms |

## 2. Comparativo `TENDENCIA_VWAP` vs. `RETORNO_VWAP`

| Setup | Trades | WR% | Total (pts) | Expectativa (pts) | Fator de Lucro | MFE Médio | MAE Médio |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `TENDENCIA_VWAP` | 5 | 20.00% | -165.0 | -33.00 | 0.60 | 77.0 | 96.0 |
| `RETORNO_VWAP` | 0 | 0.00% | +0.0 | +0.00 | 0.00 | 0.0 | 0.0 |

## 3. Quebra por Faixa Horária (Amostra sem Viés)

| Faixa Horária | Trades | WR% | Total (pts) | Expectativa (pts) | Fator de Lucro |
| --- | ---: | ---: | ---: | ---: | ---: |
| `09:00-10:00` | 0 | 0.00% | +0.0 | +0.00 | 0.00 |
| `10:00-11:30` | 1 | 0.00% | -90.0 | -90.00 | 0.00 |
| `11:30-14:00` | 0 | 0.00% | +0.0 | +0.00 | 0.00 |
| `14:00-17:00` | 4 | 25.00% | -75.0 | -18.75 | 0.77 |
| `OUTROS` | 0 | 0.00% | +0.0 | +0.00 | 0.00 |

## 4. Simulação de Controles de Risco Diário

| Regra Simulada | Trades | WR% | Total (pts) | Expectativa (pts) | Fator de Lucro | Max DD (pts) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `SEM_TRAVA_BASELINE` | 5 | 20.00% | -165.0 | -33.00 | 0.60 | 415.0 |
| `DD_DIARIO_-450PTS (-3R)` | 5 | 20.00% | -165.0 | -33.00 | 0.60 | 415.0 |
| `COOLDOWN_2_STOPS_30M` | 4 | 0.00% | -415.0 | -103.75 | 0.00 | 415.0 |
| `COOLDOWN_2_STOPS_45M` | 4 | 0.00% | -415.0 | -103.75 | 0.00 | 415.0 |
| `COOLDOWN_3_STOPS_30M` | 5 | 20.00% | -165.0 | -33.00 | 0.60 | 415.0 |
| `COOLDOWN_3_STOPS_45M` | 5 | 20.00% | -165.0 | -33.00 | 0.60 | 415.0 |

## 5. Simulação do Filtro de Veto Profit RTD (Modo Sombra)

| Alinhamento RTD | Trades | WR% | Total (pts) | Expectativa (pts) | Fator de Lucro |
| --- | ---: | ---: | ---: | ---: | ---: |
| `A_FAVOR` | 3 | 33.33% | +30.0 | +10.00 | 1.14 |
| `NEUTRO_OU_OFFLINE` | 0 | 0.00% | +0.0 | +0.00 | 0.00 |
| `CONTRA` | 2 | 0.00% | -195.0 | -97.50 | 0.00 |
| `SIM_VETO_CONTRA_ATIVO` | 3 | 33.33% | +30.0 | +10.00 | 1.14 |

## 6. Desempenho do `shadow_limite_2m` (Sinais com Stop > 150 pts)

| Total Stop Estirado | PREENCHIDO_TP | PREENCHIDO_SL | EXPIRADO_2M | INVALIDADO_100PTS | Fill Rate | WR Preenchidos | Total (pts) | Expectativa (pts) |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 4 | 0 | 2 | 2 | 0 | 50.00% | 0.00% | -260.0 | -130.00 |
