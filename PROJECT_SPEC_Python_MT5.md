# Especificação do Projeto: `Python_MT5`

## 1. Visão Geral e Objetivo
O projeto **`Python_MT5`** é uma evolução/migração do assistente operacional de Mini-Índice (`WIN`), construído originalmente sobre a base do projeto `assistente-win-profit`.

O objetivo principal é **substituir a camada de captura de dados e roteamento da Profit DLL (paga)** pela integração nativa e **100% gratuita com o MetaTrader 5 (`MetaTrader5` Python API)**, mantendo intacta toda a lógica de negócio, leitura institucional, indicadores (VWAP Diária, Ajuste Anterior, filtros de volume/fluxo) e regras operacionais já desenvolvidas.

---

## 2. Diretório de Trabalho, Repositório e Isolamento (REGRA CRÍTICA)
* **Workspace Ativo (ÚNICO permitido para leitura/escrita):**  
  `C:\Users\glaci\OneDrive\Documentos\Python_MT5`
* **Repositório GitHub Oficial do Novo Projeto:**  
  `https://github.com/glapts/python_mt5`
* **Origem da Base de Código:**  
  Todo o código Python original de `C:\Users\glaci\assistente-win-profit` já foi copiado para a pasta `Python_MT5`.
* **Restrições Absolutas:**  
  * O agente **NUNCA** deve acessar, editar, deletar ou criar arquivos fora de `C:\Users\glaci\OneDrive\Documentos\Python_MT5`. A pasta original `assistente-win-profit` deve permanecer intacta como backup.
  * Ao configurar ou usar o Git, garantir que o `remote origin` esteja apontando **exclusivamente** para `https://github.com/glapts/python_mt5` (nunca fazer push para o repositório antigo do `assistente-win-profit`).

---

## 3. Escopo Técnico da Migração (Profit DLL → MetaTrader 5)

### 3.1. O que deve ser substituído
1. **Conexão e Autenticação:** Remover dependências de `ProfitDLL.dll`, `ctypes`, callbacks de login da Nelogica e chaves de ativação. Implementar inicialização via `MetaTrader5.initialize()` conectado ao terminal MT5 local (conta Demo ou Real da corretora).
2. **Feed de Dados em Tempo Real (Ticks e Candles):**
   * Substituir callbacks de `NewTradeCallback` / `DailyCallback` por leitura nativa via:
     * `mt5.copy_ticks_from()` / `mt5.copy_ticks_range()` (para fluxo, agressão, volume e cálculo de lotes institucionais).
     * `mt5.copy_rates_from_pos()` / `mt5.copy_rates_range()` (para candles de `1Min`, `2Min`, `5Min`, `60Min` e `240Min`).
     * `mt5.symbol_info_tick()` (para cotação atual, Bid/Ask e último negócio).
3. **Símbolo / Contrato Vigente:** Garantir suporte dinâmico ao contrato vigente do Mini-Índice (ex.: `WINZ26`, `WIN$N` ou configurável via `.env`/config) com verificação via `mt5.symbol_select(symbol, True)`.
4. **Cálculo de Indicadores Institucionais (via dados do MT5):**
   * **VWAP Diária (`VWAP D`):** Calcular a partir dos ticks ou candles intradiários do pregão atual (`sum(price * volume) / sum(volume)`).
   * **Prior Cote Ajuste:** Obter/calcular o ajuste do pregão anterior ou permitir configuração/leitura automática do fechamento/ajuste do dia útil anterior.
   * **Filtro de Fluxo / Volume:** Adaptar a leitura de agressão (compra/venda via flags `TICK_FLAG_BUY` / `TICK_FLAG_SELL` do MT5) para manter os filtros de volume institucional.

### 3.2. O que deve ser preservado
* Toda a estrutura de regras operacionais, filtros de horário (ex.: janelas de blackout), gestão de risco e interface/logs já presentes na base copiada, apenas desacoplados da Profit DLL.
* Arquitetura modular: separar claramente o **Conector/Provider de Dados (`mt5_provider.py`)** da **Lógica de Estratégia/Análise**.

---

## 4. Requisitos de Ambiente
* **SO:** Windows (obrigatório para a biblioteca oficial `MetaTrader5`).
* **Dependências Python:** `MetaTrader5`, `pandas`, `numpy` (e demais bibliotecas já usadas no projeto original, atualizando o `requirements.txt`).
* **Terminal:** MetaTrader 5 instalado, aberto e logado na conta da corretora com o ativo (`WIN`) visível na Observação do Mercado.

---

## 5. Plano de Execução Sugerido para o Agente
1. **Auditoria Inicial e Git:** Mapear todos os arquivos dentro de `C:\Users\glaci\OneDrive\Documentos\Python_MT5`, verificar a configuração do Git (`remote origin` = `https://github.com/glapts/python_mt5`) e identificar todos os pontos de acoplamento com a `Profit DLL`.
2. **Design da Camada MT5:** Propor a estrutura do novo módulo conector do MT5 antes de alterar os arquivos principais.
3. **Refatoração Incremental:** Substituir a camada de dados mantendo a compatibilidade das assinaturas/estruturas de dados esperadas pelo restante do sistema.
4. **Limpeza:** Remover importações mortas, referências à `ProfitDLL.dll` e credenciais antigas da Nelogica.
5. **Teste de Validação:** Criar um script de teste rápido (`test_mt5_connection.py`) para validar conexão, captura de ticks, candles (`1m`, `5m`, `60m`, `240m`) e cálculo da VWAP.