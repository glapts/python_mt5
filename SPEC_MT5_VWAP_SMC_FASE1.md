# SPEC: Evolução do Algoritmo WIN (MT5 + Profit RTD) — Fase 1 (Auditoria, VWAP/SMC e Shadow Logging)

## 1. Objetivo e Regras Invioláveis
Evoluir o robô de Mini Índice (WIN) em execução no MetaTrader 5 (tempo gráfico M1) para:
1. Migrar o payoff padrão para **Alvo de 175 pontos / Stop técnico máximo de 150 pontos** (assegurando R:R líquido > 1:1 após taxas B3 e slippage).
2. Integrar leitura determinística de **VWAP intraday + distância elástica + BoS/CHoCH + recusa M1** com filtro espacial de zonas HTF (FVG/liquidez).
3. Conectar o **Profit via RTD (COM direto, sem Excel)** em processo assíncrono isolado rodando estritamente em **modo sombra (shadow logging)** nesta Fase 1.

### Restrições Arquiteturais Obrigatórias
- **NÃO ALTERAR** nenhuma fórmula matemática existente e já validada do algoritmo atual (FVG, iFVG, cálculos centrais de indicadores ou contagem de candles).
- **NÃO TOCAR** em diretórios legados ou projetos fora do workspace ativo.
- Toda nova regra de entrada, filtro ou integração RTD deve ser implementada de forma modular e controlada por **feature flags** explícitas em arquivo de configuração.
- Separação rígida entre **execução determinística (100% MT5)** e **telemetria auxiliar (Profit RTD)**. O robô NUNCA pode aguardar snapshot do Profit para disparar uma ordem no MT5.

---

## 2. Etapa 0 — Checklist de Auditoria Obrigatória (Antes de Qualquer Código)
Antes de propor ou alterar código, o agente deve inspecionar o repositório atual e responder objetivamente:
1. **VWAP Intraday:** O código já calcula a VWAP desde a abertura do pregão (por volume financeiro ou tick volume) e a distância atual do preço em pontos e desvios-padrão ($\sigma$)? Se não, qual fonte de ticks/barras do MT5 já está disponível no loop?
2. **Zonas HTF (FVG / Liquidez):** Quais tempos gráficos maiores (5M, 10M, 15M, 30M, 60M) já têm zonas de FVG/liquidez calculadas em tempo real e acessíveis no momento do gatilho M1?
3. **Trava de Perda Máxima Atual:** A trava existente de "3 trades perdedores" (atualmente desativada para testes em demo) contabiliza **3 perdas seguidas** ou **3 perdas totais no dia**? Onde ela está localizada?
4. **Estrutura de Envio e Logs:** Como o robô envia ordens atualmente (`order_send`), se usa `order_check` no caminho crítico e qual é o formato atual dos logs de operações (CSV, JSONL, SQLite ou console)?

---

## 3. Arquitetura Híbrida Desacoplada (MT5 + Profit RTD)

### 3.1 Motor Primário (100% MetaTrader 5)
- Responsável exclusivo por: ingestão de ticks/OHLC M1, cálculo da VWAP, detecção de pivôs (`CHoCH`/`BoS`), validação de zonas HTF, gatilho de recusa e disparo de ordens.
- O dicionário base de requisição de ordem (`order_send`) deve ser pré-alocado, sem chamadas bloqueantes desnecessárias no momento do disparo.

### 3.2 Coletor Assíncrono Profit RTD (Modo Sombra na Fase 1)
- Conexão direta ao servidor COM `RTDTrading.RTDServer` via `pywin32` ou `comtypes` (sem Excel).
- Atributos mínimos assinados do contrato vigente de WIN: `ULT`, `QUL`, `ACP`, `AVD`, `OCP`, `OVD`, `NEG`.
- Processo/thread totalmente isolado escrevendo em cache compartilhado em memória (sem bloquear o loop do MT5).
- Mantém janela móvel de **15 segundos** e **30 segundos** contabilizando ocorrências e predominância dos players institucionais monitorados (`Goldman`, `Merrill`, `UBS`, `JP Morgan`, `Morgan`, `BTG` — lista configurável).
- **Comportamento na Fase 1:** `ENABLE_PROFIT_VETO = False` e `ENABLE_PROFIT_TARGET_EXTENDER = False`. Apenas grava o snapshot dos players no log no milissegundo de cada sinal. Se o Profit estiver fechado ou o RTD cair, o robô MT5 continua operando normalmente e registra `rtd_status = "OFFLINE"`.

---

## 4. Máquina de Estados Determinística (Espelhada para Alta e Baixa)

Avaliação executada estritamente no **fechamento do candle M1 ($t$)**, nunca em candle aberto.

### 4.1 Regime Macro (VWAP)
- `ABAIXO_VWAP`: preço sustentado abaixo da VWAP intraday → viés principal **VENDA**.
- `ACIMA_VWAP`: preço sustentado acima da VWAP intraday → viés principal **COMPRA**.
- Calcular continuamente:
  - `dist_vwap_pts = C_t - VWAP_t`
  - `dist_vwap_sigma = (C_t - VWAP_t) / std_vwap_t`

### 4.2 Detecção Matemática de Pivôs, CHoCH e BoS no M1
- **Pivôs (Swings):** Fractal curto configurável ($k = 2$ ou $3$ candles para cada lado) filtrado por deslocamento mínimo (`MIN_SWING_PTS = 100` a `120` pts) para ignorar ruído lateral.
- **CHoCH (Change of Character):** Fechamento de corpo ($C_t$) rompendo o último pivô estrutural contrário (não considerar apenas pavio).
- **BoS (Break of Structure):** Fechamento subsequente rompendo o pivô recém-formado na nova direção.

### 4.3 Gatilhos de Recusa M1 (Exemplo para Venda; Espelhar para Compra)
Acionado se **Regra A** OU **Regra B** for verdadeira, com confirmação de volume:
- **Regra A (Engolfo / Stop do Candle Anterior):**
  - $C_{t-1} > O_{t-1}$ e $C_t < O_t$
  - $C_t < L_{t-1}$ (modo estrito) ou $C_t < O_{t-1}$ (modo corpo, configurável)
  - Flag opcional de varredura (*Sweep*): $H_t \ge H_{t-1}$
- **Regra B (Pavio de Defesa):**
  - Pavio superior $\ge 2 \times |C_t - O_t|$
  - Fechamento no terço inferior: $(C_t - L_t) / (H_t - L_t) \le 0.35$
- **Filtro de Esforço (Volume):**
  - $\text{Vol}_t \ge 1.2 \times \text{SMA}(\text{Vol}, 20)$

### 4.4 Matriz de Setups Autorizados (Exemplo `ABAIXO_VWAP`; Espelhar em `ACIMA_VWAP`)
1. **Setup A — `TENDENCIA_VWAP` (A favor do regime macro):**
   - Condição espacial: preço próximo à VWAP (ex.: `0` a `350` pts abaixo da VWAP) ou retestando zona de FVG/liquidez HTF a favor da queda.
   - Gatilho: perda da base de compressão (`CHoCH` interno de baixa) ou recusa M1 válida.
   - Venda **bloqueada** se o preço estiver esticado ($\ge 600$ pts abaixo da VWAP) para evitar venda em fundo.
2. **Setup B — `RETORNO_VWAP` (Contra-tendência / Retorno Elástico):**
   - Condição espacial obrigatória: preço esticado (`|dist_vwap_pts| >= 600` pts OU `|dist_vwap_sigma| >= 2.0`) **E** confluente com zona de liquidez/FVG de tempo gráfico maior.
   - Gatilho mais rígido: exige `CHoCH` de alta no M1 (ou *sweep* de mínima anterior + engolfo/fundo duplo) para evitar apanhar faca caindo.
   - Compra **bloqueada** se `|dist_vwap_pts| < 600` pts (zona de miolo/proximidade da VWAP).

---

## 5. Gestão de Risco, Payoff e Resolução do Stop Esticado

### 5.1 Cálculo do Stop Estrutural
- **Venda:** $\text{SL} = \max(H_t, H_{t-1}) + \text{BUFFER}$
- **Compra:** $\text{SL} = \min(L_t, L_{t-1}) - \text{BUFFER}$
- `BUFFER_PTS = 20` (4 ticks no WIN).
- `STOP_DIST = |Preco_Entrada - SL|`

### 5.2 Regra de Execução por Corredor de Risco
- `STOP_DIST < 60 pts`: ajustar SL mínimo para `60 pts` (ou filtrar conforme flag) para evitar stop no ruído.
- `60 pts <= STOP_DIST <= 150 pts`: executar **A MERCADO** no MT5 com **TP padrão = 175 pontos** (Opção A).
- `STOP_DIST > 150 pts`: **NÃO EXECUTAR A MERCADO E NÃO PENDURAR ORDEM LIMITE REAL NA FASE 1.**
  - Registrar decisão como `SKIP_STOP_ESTIRADO`.
  - Acionar **Shadow Simulator de Ordem Limite**: simular internamente uma ordem limite nos 50% do candle $t$ com validade máxima de 2 minutos (`120s`) **E regra de invalidação imediata** caso o preço ande `100 pontos` a favor antes de preencher. Gravar no log se teria preenchido e qual seria o resultado (TP/SL) para validação estatística futura.

### 5.3 Controles de Risco Diário (Demo vs. Real)
- Em **modo DEMO (Fase 1)**: manter o robô operando o pregão inteiro sem desligamento precoce, para construir amostra sem viés de horário (meta: 150 a 300 trades em 10 a 15 pregões variados).
- Implementar em paralelo o cálculo de **simulação de risco diário** no relatório pós-pregão:
  - Drawdown líquido diário (`-450 pts` / `-3R`) em vez de contagem bruta de 3 stops.
  - Simulação de *cooldown* de 30 e 45 minutos após 2 ou 3 stops consecutivos.
  - Quebra de performance por faixa horária (`09:00-10:00`, `10:00-11:30`, `11:30-14:00`, `14:00-17:00`).

---

## 6. Telemetria e Logs Obrigatórios (CSV / JSONL)
Cada sinal gerado (executado ou descartado) deve gravar uma linha estruturada contendo:
- `timestamp_sinal`, `timestamp_ordem_mt5`, `latencia_envio_ms`
- `ativo`, `direcao` (`BUY`/`SELL`), `setup` (`TENDENCIA_VWAP`/`RETORNO_VWAP`)
- `regime_vwap`, `vwap_valor`, `dist_vwap_pts`, `dist_vwap_sigma`
- `htf_zona_confluente` (ex.: `FVG_15M`, `FVG_60M`, `NONE`)
- `gatilho_tipo` (`ENGOLFO`, `PAVIO_DEFESA`, `CHOCH_BOS`)
- `decisao` (`EXECUTADO_MERCADO`, `SKIP_STOP_ESTIRADO`, `SKIP_ZONA_PROIBIDA`)
- `preco_entrada`, `sl_pontos`, `tp_pontos`, `resultado_pontos`, `motivo_saida` (`TP`, `SL`, `ZERAGEM_HORARIO`)
- `mfe_pts` (Maximum Favorable Excursion — máximo de pontos a favor durante o trade)
- `mae_pts` (Maximum Adverse Excursion — máximo de pontos contra durante o trade)
- `shadow_limite_2m_status` (`NAO_APLICAVEL`, `PREENCHIDO_TP`, `PREENCHIDO_SL`, `EXPIRADO_2M`, `INVALIDADO_100PTS`)
- `rtd_status`, `rtd_inst_saldo_15s`, `rtd_inst_saldo_30s`, `rtd_players_ativos` (ex.: lista/contagem de Goldman, Merrill, UBS, JP Morgan no momento do sinal)

---

## 7. Critérios de Aceite da Fase 1 (Gate para Fase 2)
- Nenhum teste ou fórmula matemática legada quebrada.
- Execução MT5 estável sem bloqueios mesmo com Profit fechado (`rtd_status = OFFLINE`).
- Script de relatório pós-pregão gerando automaticamente: Taxa de Acerto, Expectativa em pontos, Fator de Lucro, comparativo `TENDENCIA_VWAP` vs. `RETORNO_VWAP`, simulação do filtro de veto Profit RTD (a favor vs. neutro vs. contra) e resultado do `shadow_limite_2m`.