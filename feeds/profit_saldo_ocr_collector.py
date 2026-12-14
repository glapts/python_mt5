"""
feeds/profit_saldo_ocr_collector.py
========================================================================================
Coletor Silencioso de Players Institucionais (Goldman, Merrill, UBS, JP Morgan, Morgan,
BTG) via Captura Win32 (`PrintWindow`) + Pré-Processamento NumPy + OCR Nativo do Windows 11
(`Windows.Media.Ocr`) na aba `Saldo` do Times & Trades do Nelogica Profit Pro.

Princípios arquiteturais:
  1. Custo R$ 0 e zero dependências externas adicionais (apenas stdlib + numpy + WinRT nativo).
  2. ZERO roubo de foco, ZERO cliques de mouse, ZERO uso de Clipboard (`Ctrl+C`).
  3. Precisão matemática via saldo acumulado (`Vol. Qtd`): calcula `Δ15s` e `Δ30s` exatos
     por corretora sem perder contratos em rajadas de alta frequência.
  4. Totalmente isolado do motor MT5: roda em thread dedicada + worker PowerShell/WinRT
     persistente (~40-80ms/frame); `get_snapshot()` é leitura O(1) em RAM (< 0.01ms).
  5. Proteção anti-glitch OCR: descarta saltos fisicamente impossíveis (ex.: inversão
     espúria de sinal `-31.051` -> `+31.051` em 1 segundo).
========================================================================================
"""

from __future__ import annotations

import ctypes
import json
import logging
import os
import re
import struct
import subprocess
import tempfile
import threading
import time
from collections import deque
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Deque, Dict, Iterable, List, Optional, Sequence, Tuple

import numpy as np

from core.smc.vwap_smc_config import DEFAULT_RTD_PLAYERS
from feeds.profit_rtd_collector import RtdSnapshot

logger = logging.getLogger(__name__)

# Aliases tolerantes a pequenas variações de OCR na fonte da grade do Profit Pro
# (ordenados por precedência de comprimento para garantir JP Morgan antes de Morgan).
OCR_PLAYER_ALIASES: Dict[str, Tuple[str, ...]] = {
    "JP Morgan": (
        "JP MORGAN",
        "J P MORGAN",
        "JPMORGAN",
        "IP MORGAN",
        "I P MORGAN",
        "LP MORGAN",
        "JF MORGAN",
        "JR MORGAN",
        "1P MORGAN",
        "J.P MORGAN",
    ),
    "Merrill": (
        "MERRILL",
        "MERRIL",
        "MERILL",
        "MERRII",
        "MERRI",
        "BOFA",
        "BANK OF AMERICA",
    ),
    "Goldman": (
        "GOLDMAN",
        "GOLDM",
        "G0LDMAN",
        "GOLDNAN",
        "GOLDMARI",
    ),
    "UBS": (
        "UBS",
        "U8S",
        "U BS",
        "UB5",
        "I JBS",
        "IJBS",
        "JBS",
        "BS",
    ),
    "Morgan": (
        "MORGAN",
        "M0RGAN",
        "MORGA",
        "MORGAN STANLEY",
    ),
    "BTG": (
        "BTG",
        "8TG",
        "BT6",
        "BTG PACTUAL",
    ),
}

# Script PowerShell persistente que carrega Windows.Media.Ocr uma única vez e
# processa caminhos de BMP enviados via stdin, retornando JSON em 1 linha por frame.
_PERSISTENT_WINRT_OCR_PS = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]
function Await($WinRtTask, $ResultType) {
    $netTask = $asTaskGeneric.MakeGenericMethod($ResultType).Invoke($null, @($WinRtTask))
    $netTask.Wait(-1) | Out-Null
    $netTask.Result
}
[Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime] | Out-Null
[Windows.Graphics.Imaging.SoftwareBitmap, Windows.Graphics.Imaging, ContentType=WindowsRuntime] | Out-Null
[Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime] | Out-Null
$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
if ($null -eq $engine) {
    [Console]::Out.WriteLine('{"ok":false,"error":"OcrEngine indisponivel"}')
    [Console]::Out.Flush()
    exit 1
}
[Console]::Out.WriteLine('{"ready":true}')
[Console]::Out.Flush()

while ($true) {
    $path = [Console]::In.ReadLine()
    if ($null -eq $path) { break }
    $path = $path.Trim()
    if ($path -eq '' -or $path -eq '__EXIT__') { break }
    try {
        $bytes = [System.IO.File]::ReadAllBytes($path)
        $ms = New-Object System.IO.MemoryStream(,$bytes)
        try {
            $ras = [System.IO.WindowsRuntimeStreamExtensions]::AsRandomAccessStream($ms)
            try {
                $decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($ras)) ([Windows.Graphics.Imaging.BitmapDecoder])
                $bitmap = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
                try {
                    $res = Await ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
                    $words = New-Object System.Collections.Generic.List[object]
                    foreach ($line in $res.Lines) {
                        foreach ($w in $line.Words) {
                            $r = $w.BoundingRect
                            $words.Add(@{
                                t = $w.Text
                                x = [int][math]::Round([double]$r.X)
                                y = [int][math]::Round([double]$r.Y)
                                w = [int][math]::Round([double]$r.Width)
                                h = [int][math]::Round([double]$r.Height)
                            })
                        }
                    }
                    $ang = 0.0
                    if ($null -ne $res.TextAngle) { $ang = [double]$res.TextAngle }
                    $payload = @{ ok = $true; angle = $ang; words = $words } | ConvertTo-Json -Compress -Depth 4
                    [Console]::Out.WriteLine($payload)
                    [Console]::Out.Flush()
                } finally {
                    if ($null -ne $bitmap) { $bitmap.Dispose() }
                }
            } finally {
                if ($null -ne $ras) { $ras.Dispose() }
            }
        } finally {
            if ($null -ne $ms) { $ms.Dispose() }
        }
    } catch {
        $err = ($_.Exception.Message -replace '[\r\n]+', ' ')
        $payload = @{ ok = $false; error = $err } | ConvertTo-Json -Compress
        [Console]::Out.WriteLine($payload)
        [Console]::Out.Flush()
    }
}
"""


def _normalize_ocr_text(raw: str) -> str:
    s = re.sub(r"[^A-Z0-9 ]+", " ", (raw or "").strip().upper())
    return re.sub(r"\s+", " ", s).strip()


def match_ocr_player(
    raw_name: str,
    enabled_players: Sequence[str] = DEFAULT_RTD_PLAYERS,
) -> Optional[str]:
    """
    Identifica o nome canônico do player institucional a partir de uma linha OCR da
    coluna `Corretora` (com precedência garantida de `JP Morgan` antes de `Morgan`).
    """
    norm = _normalize_ocr_text(raw_name)
    if not norm:
        return None

    enabled_map = {_normalize_ocr_text(p): p.strip() for p in enabled_players if p and p.strip()}
    # Monta tabela de padrões ordenada por comprimento descendente
    patterns: List[Tuple[str, str]] = []
    seen: set[str] = set()
    for canon, aliases in OCR_PLAYER_ALIASES.items():
        cfg_label = enabled_map.get(_normalize_ocr_text(canon))
        if not cfg_label:
            continue
        for al in (canon,) + aliases:
            al_norm = _normalize_ocr_text(al)
            if al_norm and al_norm not in seen:
                patterns.append((cfg_label, al_norm))
                seen.add(al_norm)
    for norm_k, cfg_label in enabled_map.items():
        if norm_k not in seen:
            patterns.append((cfg_label, norm_k))
            seen.add(norm_k)

    patterns.sort(key=lambda item: len(item[1]), reverse=True)
    for label, pat in patterns:
        if len(pat) <= 3:
            # Evita falso positivo em siglas curtas (UBS / BTG) exigindo fronteira de token
            if pat in norm.split():
                return label
        else:
            if pat in norm:
                return label
    return None


def parse_ptbr_signed_int(raw: str, *, allow_comma_thousands: bool = False) -> Optional[int]:
    """
    Faz parsing de saldo de contratos em formato pt-BR da coluna `Vol. Qtd` do Profit
    (ex.: `'17.162'` -> `17162`, `'-31.131'` -> `-31131`, `'8.256'` -> `8256`, `'-25'` -> `-25`).
    Quando `allow_comma_thousands=True`, aceita `,` lido pelo OCR no lugar do `.` de milhar
    estritamente com grupos de 3 dígitos (`'7,803'` -> `7803`), rejeitando percentuais (`'11,63'`).
    """
    s = (raw or "").strip()
    if not s:
        return None
    # Normaliza traços Unicode de OCR (en-dash, em-dash, minus sign) e espaços ao redor do sinal
    s = s.replace("\u2212", "-").replace("\u2013", "-").replace("\u2014", "-")
    s = re.sub(r"\s+", "", s)
    if "," in s:
        if allow_comma_thousands and re.fullmatch(r"[+-]?\d{1,3}(?:[.,]\d{3})+", s):
            s = s.replace(",", ".")
        else:
            return None
    # Aceita opcionalmente sinal + ou - seguido de dígitos e separadores de milhar '.'
    if not re.fullmatch(r"[+-]?\d{1,3}(?:\.\d{3})*", s):
        # Também aceita inteiros sem ponto (ex.: 351, -825, -1240)
        if not re.fullmatch(r"[+-]?\d{1,7}", s):
            return None
    try:
        return int(s.replace(".", ""))
    except ValueError:
        return None


def parse_saldo_ocr_words(
    words: Sequence[Dict[str, Any]],
    image_width: int,
    *,
    players: Sequence[str] = DEFAULT_RTD_PLAYERS,
    row_y_tolerance: int = 16,
) -> Dict[str, int]:
    """
    Converte a lista de palavras com bounding boxes `(t, x, y, w, h)` retornada pelo OCR
    em `{player: saldo_contratos}` lendo as colunas `Corretora` e `Vol. Qtd` (ou `Saldo`).
    Funciona tanto com as 5 colunas padrão do Profit quanto com tabela reduzida (`Corretora` + `Vol. Qtd`).
    """
    if not words or image_width <= 0:
        return {}

    # 1. Detecta cabeçalho (topo da imagem, menor Y) para inferir limites X das colunas
    min_y = min(int(w.get("y", 0)) for w in words)
    header_words = [w for w in words if int(w.get("y", 0)) <= min_y + row_y_tolerance * 2]

    corretora_x_min = 0
    corretora_x_max = int(image_width * 0.38)
    qty_x_min = int(image_width * 0.62)
    qty_x_max = int(image_width * 0.87)

    x_pct: Optional[int] = None
    x_vol_fin: Optional[int] = None
    x_qtd: Optional[int] = None
    x_media: Optional[int] = None
    x_corretora: Optional[int] = None

    for hw in header_words:
        txt = _normalize_ocr_text(str(hw.get("t", "")))
        hx = int(hw.get("x", 0))
        if "CORRET" in txt or "AGENTE" in txt:
            x_corretora = hx
        elif txt in ("0 0", "00", "PCT") or "%" in str(hw.get("t", "")):
            x_pct = hx
        elif "FIN" in txt:
            x_vol_fin = hx
        elif "QTD" in txt or "SALDO" in txt:
            x_qtd = hx
        elif "MED" in txt:
            x_media = hx

    # `Corretora` é sempre a coluna textual mais à esquerda (cabeçalho pode vir centralizado!)
    corretora_x_min = 0
    if x_pct is not None and x_pct > 40:
        corretora_x_max = x_pct - 10
    elif x_vol_fin is not None and x_vol_fin > 40:
        corretora_x_max = x_vol_fin - 40
    elif x_qtd is not None and x_qtd > 40:
        corretora_x_max = x_qtd - 20

    if x_qtd is not None:
        # A coluna Vol. Qtd é alinhada à direita ao redor/à direita do cabeçalho "Qtd"/"Saldo"
        left_bound = x_qtd - int(image_width * 0.14)
        if x_vol_fin is not None:
            left_bound = max(left_bound, x_vol_fin + int(image_width * 0.08))
        right_bound = (x_media - 10) if (x_media is not None and x_media > x_qtd + 20) else image_width
        qty_x_min = max(corretora_x_max, left_bound)
        qty_x_max = max(qty_x_min + 40, right_bound)
    elif x_media is not None and x_vol_fin is not None:
        qty_x_min = x_vol_fin + int(image_width * 0.08)
        qty_x_max = x_media - 10

    # 2. Agrupa palavras por linha (Y central) ignorando o cabeçalho
    body_words = [w for w in words if int(w.get("y", 0)) > min_y + row_y_tolerance * 2]
    if not body_words:
        return {}

    sorted_words = sorted(body_words, key=lambda item: (int(item.get("y", 0)), int(item.get("x", 0))))
    rows: List[Tuple[float, List[Dict[str, Any]]]] = []
    for w in sorted_words:
        cy = float(w.get("y", 0)) + float(w.get("h", 0)) * 0.5
        if rows and abs(cy - rows[-1][0]) <= row_y_tolerance:
            rows[-1][1].append(w)
            # Atualiza Y médio suavemente
            avg_y = sum(float(it.get("y", 0)) + float(it.get("h", 0)) * 0.5 for it in rows[-1][1]) / len(rows[-1][1])
            rows[-1] = (avg_y, rows[-1][1])
        else:
            rows.append((cy, [w]))

    # 3. Extrai (Corretora -> Saldo Vol. Qtd) por linha
    result: Dict[str, int] = {}
    for _cy, row_words in rows:
        row_words_sorted = sorted(row_words, key=lambda it: int(it.get("x", 0)))
        name_tokens = [
            str(it.get("t", ""))
            for it in row_words_sorted
            if corretora_x_min <= int(it.get("x", 0)) <= corretora_x_max
        ]
        if not name_tokens:
            continue
        player = match_ocr_player(" ".join(name_tokens), enabled_players=players)
        if player is None:
            continue

        # Coleta tokens na faixa da coluna Vol. Qtd (pode haver '-' separado do número em OCR!)
        qty_tokens = [
            str(it.get("t", "")).strip()
            for it in row_words_sorted
            if qty_x_min <= int(it.get("x", 0)) <= qty_x_max
        ]
        # Ignora setas/ruídos isolados de 1 letra como 't' / 'i' / 'v' / '↑' / '↓'
        parsed_val: Optional[int] = None
        if qty_tokens:
            joined = "".join(t for t in qty_tokens if re.search(r"[\d+-]", t))
            parsed_val = parse_ptbr_signed_int(joined, allow_comma_thousands=True)
            if parsed_val is None:
                for tok in reversed(qty_tokens):
                    v = parse_ptbr_signed_int(tok, allow_comma_thousands=True)
                    if v is not None:
                        parsed_val = v
                        break

        # Fallback: se o usuário reduziu para apenas 2 colunas e o cabeçalho não bateu, pega último inteiro da linha
        if parsed_val is None and x_media is None:
            for it in reversed(row_words_sorted):
                if int(it.get("x", 0)) > corretora_x_max:
                    v = parse_ptbr_signed_int(str(it.get("t", "")), allow_comma_thousands=True)
                    if v is not None:
                        parsed_val = v
                        break

        if parsed_val is not None:
            result[player] = parsed_val

    return result


def _bilinear_upscale_gray(img: np.ndarray, scale: int) -> np.ndarray:
    """Ampliação bilinear suave em NumPy puro (evita degraus que quebram letras como 'U'/'B')."""
    if scale <= 1:
        return img
    h, w = img.shape
    nh, nw = h * scale, w * scale
    ys = np.linspace(0, h - 1, nh, dtype=np.float32)
    xs = np.linspace(0, w - 1, nw, dtype=np.float32)
    y0 = np.floor(ys).astype(np.int32)
    x0 = np.floor(xs).astype(np.int32)
    y1 = np.minimum(y0 + 1, h - 1)
    x1 = np.minimum(x0 + 1, w - 1)
    wy = (ys - y0)[:, None]
    wx = (xs - x0)[None, :]
    f = img.astype(np.float32)
    top = f[y0][:, x0] * (1.0 - wx) + f[y0][:, x1] * wx
    bot = f[y1][:, x0] * (1.0 - wx) + f[y1][:, x1] * wx
    return np.clip(top * (1.0 - wy) + bot * wy, 0.0, 255.0).astype(np.uint8)


def normalize_profit_grid_bgr(bgr: np.ndarray, scale: int = 2) -> np.ndarray:
    """
    Normaliza uma captura BGR da grade `Saldo` do Profit Pro para texto PRETO nítido em
    fundo BRANCO em TODAS as linhas (tanto linhas escuras com texto branco como `BTG` quanto
    linhas destacadas em verde/rosa com texto preto como `Goldman`, `Merrill`, `UBS`, `JP Morgan`, `Morgan`),
    limpa a coluna de checkboxes à esquerda e amplia suavemente para maximizar a acurácia do OCR.
    """
    if bgr.ndim != 3 or bgr.shape[2] < 3:
        raise ValueError("Esperado array BGR (H, W, 3)")
    # Luminância perceptual (BT.601)
    gray = (
        0.114 * bgr[:, :, 0].astype(np.float32)
        + 0.587 * bgr[:, :, 1].astype(np.float32)
        + 0.299 * bgr[:, :, 2].astype(np.float32)
    )
    # Inverte apenas linhas de fundo escuro (mediana < 125) -> todas ficam texto escuro em fundo claro!
    row_medians = np.median(gray, axis=1, keepdims=True)
    dark_rows = row_medians < 125.0
    norm = np.where(dark_rows, 255.0 - gray, gray)

    # Estica contraste preservando suavidade antialiasing
    out = np.clip((norm - 35.0) * (255.0 / 185.0), 0.0, 255.0).astype(np.uint8)

    # Limpa a faixa estreita dos checkboxes (☐) à esquerda (x < 24 px) para não confundir siglas curtas como BTG/UBS
    if out.shape[1] > 120:
        out[:, :24] = 255

    if scale > 1:
        out = _bilinear_upscale_gray(out, scale)

    return np.stack([out, out, out], axis=2)


def _write_bgr_bmp(path: Path, bgr: np.ndarray) -> None:
    """Grava array BGR (H, W, 3) uint8 como BMP 24-bit top-down sem dependências externas."""
    h, w, _ = bgr.shape
    row_bytes = w * 3
    pad = (4 - (row_bytes % 4)) % 4
    if pad:
        padded = np.concatenate([bgr, np.zeros((h, pad), dtype=np.uint8).reshape(h, pad // 1)[:, :pad]], axis=1) if False else None
        buf = bytearray((row_bytes + pad) * h)
        raw = bgr.tobytes()
        stride = row_bytes + pad
        for y in range(h):
            s_off = y * row_bytes
            d_off = y * stride
            buf[d_off : d_off + row_bytes] = raw[s_off : s_off + row_bytes]
        img_bytes = bytes(buf)
    else:
        img_bytes = np.ascontiguousarray(bgr).tobytes()

    hdr = struct.pack("<2sIHHI", b"BM", 54 + len(img_bytes), 0, 0, 54)
    dib = struct.pack("<IiiHHIIiiII", 40, w, -h, 1, 24, 0, len(img_bytes), 0, 0, 0, 0)
    path.write_bytes(hdr + dib + img_bytes)


class PlayerSaldoWindow:
    """
    Janela móvel determinística de 15s e 30s sobre o SALDO ACUMULADO por player institucional
    lido da aba `Saldo` do Profit Pro. 100% pura em Python (testável offline sem Windows/OCR).
    """

    def __init__(
        self,
        players: Sequence[str] = DEFAULT_RTD_PLAYERS,
        window_short_sec: float = 15.0,
        window_long_sec: float = 30.0,
        max_single_step_jump: int = 25_000,
    ):
        self.players = tuple(p.strip() for p in players if p and p.strip())
        self.window_short_sec = max(1.0, float(window_short_sec))
        self.window_long_sec = max(self.window_short_sec, float(window_long_sec))
        self.max_single_step_jump = max(1000, int(max_single_step_jump))

        # Histórico por player: deque de (epoch_sec, saldo_acumulado_int)
        self._history: Dict[str, Deque[Tuple[float, int]]] = {p: deque() for p in self.players}
        self._pending_outlier: Dict[str, Tuple[int, float]] = {}
        self._active_topic: str = "PROFIT_SALDO_OCR"
        self._diagnostic_logged: bool = False

    def _prune(self, now_epoch: float) -> None:
        # Mantém pequena margem além de window_long_sec para ter âncora precisa em t - 30s
        cutoff = now_epoch - (self.window_long_sec + 15.0)
        for dq in self._history.values():
            while len(dq) > 2 and dq[1][0] < cutoff:
                dq.popleft()

    def _delta_since(self, dq: Deque[Tuple[float, int]], now_epoch: float, lookback_sec: float) -> int:
        if len(dq) < 2:
            return 0
        latest_ts, latest_val = dq[-1]
        if (now_epoch - latest_ts) > self.window_long_sec:
            return 0
        target_ts = now_epoch - lookback_sec
        # Escolhe a amostra mais recente com ts <= target_ts; se não houver, usa a mais antiga disponível
        ref_val = dq[0][1]
        for sample_ts, sample_val in dq:
            if sample_ts <= target_ts:
                ref_val = sample_val
            else:
                break
        return int(latest_val - ref_val)

    def ingest_balances(
        self,
        balances: Dict[str, int],
        now_epoch: Optional[float] = None,
    ) -> RtdSnapshot:
        """
        Recebe um mapa `{player: saldo_acumulado}` de um frame OCR, aplica filtro anti-glitch
        (descarta salto espúrio único como inversão de sinal OCR), atualiza o histórico e retorna `RtdSnapshot`.
        """
        ts = float(time.time() if now_epoch is None else now_epoch)
        self._prune(ts)

        accepted_count = 0
        for player, raw_val in balances.items():
            if player not in self._history:
                continue
            val = int(raw_val)
            dq = self._history[player]
            if dq:
                prev_ts, prev_val = dq[-1]
                jump = abs(val - prev_val)
                dt = max(0.01, ts - prev_ts)
                if jump > self.max_single_step_jump and dt < 5.0:
                    # Suspeita de glitch de OCR (ex.: '-' não lido -> -31000 vira +31000):
                    # exige 2 leituras consecutivas coerentes para aceitar (caso seja reset real de pregão)
                    pend = self._pending_outlier.get(player)
                    if pend is not None and abs(val - pend[0]) <= 5000 and (ts - pend[1]) <= 5.0:
                        logger.info(
                            "[PROFIT SALDO OCR] Reset/transição confirmada para %s (%d -> %d)",
                            player,
                            prev_val,
                            val,
                        )
                        dq.clear()
                        dq.append((ts, val))
                        self._pending_outlier.pop(player, None)
                        accepted_count += 1
                    else:
                        self._pending_outlier[player] = (val, ts)
                        logger.debug(
                            "[PROFIT SALDO OCR] Glitch descartado para %s: %d -> %d em %.2fs",
                            player,
                            prev_val,
                            val,
                            dt,
                        )
                        continue
                else:
                    self._pending_outlier.pop(player, None)
            dq.append((ts, val))
            accepted_count += 1

        if accepted_count > 0 and not self._diagnostic_logged:
            self._diagnostic_logged = True
            snap_str = ", ".join(
                f"{p}={self._history[p][-1][1]:+d}"
                for p in self.players
                if self._history[p]
            )
            logger.info("[PROFIT SALDO OCR DIAG] Players ancorados ao vivo: %s", snap_str)

        return self.build_snapshot(now_epoch=ts, status="ONLINE")

    def build_snapshot(
        self,
        now_epoch: Optional[float] = None,
        status: str = "ONLINE",
        error_message: str = "",
    ) -> RtdSnapshot:
        ts = float(time.time() if now_epoch is None else now_epoch)
        self._prune(ts)

        saldo_15 = 0
        saldo_30 = 0
        ev_15 = 0
        ev_30 = 0
        active_deltas: List[Tuple[int, str, int]] = []  # (abs_delta30, player, delta30)
        totals_seen: List[str] = []

        for player in self.players:
            dq = self._history[player]
            if not dq or (ts - dq[-1][0]) > self.window_long_sec:
                continue
            d15 = self._delta_since(dq, ts, self.window_short_sec)
            d30 = self._delta_since(dq, ts, self.window_long_sec)
            saldo_15 += d15
            saldo_30 += d30
            if d15 != 0:
                ev_15 += 1
            if d30 != 0:
                ev_30 += 1
                active_deltas.append((abs(d30), player, d30))
            totals_seen.append(f"{player}={dq[-1][1]:+d}")

        if active_deltas:
            # Ordena pelos players mais ativos na janela de 30s
            active_deltas.sort(key=lambda item: (-item[0], item[1]))
            players_txt = ",".join(f"{p}:{d:+d}" for _, p, d in active_deltas)
        elif totals_seen:
            # Sem variação nos últimos 30s, mas OCR ativo: registra leitura atual para auditoria
            players_txt = "OCR:" + ",".join(totals_seen)
        else:
            players_txt = ""

        return RtdSnapshot(
            rtd_status=status,
            rtd_inst_saldo_15s=float(saldo_15),
            rtd_inst_saldo_30s=float(saldo_30),
            rtd_players_ativos=players_txt,
            events_15s=ev_15,
            events_30s=ev_30,
            flow_source="SALDO_OCR" if totals_seen else "NONE",
            updated_at_epoch=ts,
            error_message=error_message,
            active_topic=self._active_topic,
        )


def _find_profit_saldo_grid_hwnd() -> Optional[Tuple[int, Tuple[int, int, int, int]]]:
    """
    Localiza dinamicamente o `TGridView` visível da aba `Saldo` (`BalanceAgentTradesPanel`)
    dentro de qualquer janela do `profitchart.exe` em execução.
    Retorna `(hwnd, (left, top, width, height))` ou `None`.
    """
    if os.name != "nt":
        return None
    user32 = ctypes.windll.user32
    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    profit_top: List[int] = []

    def _enum_top(hwnd: int, _lparam: int) -> bool:
        if user32.IsWindowVisible(hwnd):
            cls = ctypes.create_unicode_buffer(128)
            user32.GetClassNameW(hwnd, cls, 128)
            if cls.value == "TProfitChartForm":
                profit_top.append(int(hwnd))
        return True

    user32.EnumWindows(WNDENUMPROC(_enum_top), 0)
    if not profit_top:
        return None

    def _visible_children(parent_hwnd: int) -> List[Tuple[int, str, str, Tuple[int, int, int, int]]]:
        items: List[Tuple[int, str, str, Tuple[int, int, int, int]]] = []

        def _cb(hwnd: int, _lp: int) -> bool:
            if user32.IsWindowVisible(hwnd):
                cls = ctypes.create_unicode_buffer(128)
                txt = ctypes.create_unicode_buffer(128)
                user32.GetClassNameW(hwnd, cls, 128)
                user32.GetWindowTextW(hwnd, txt, 128)
                rect = wintypes.RECT()
                user32.GetWindowRect(hwnd, ctypes.byref(rect))
                items.append((int(hwnd), cls.value, txt.value, (rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top)))
            return True

        user32.EnumChildWindows(parent_hwnd, WNDENUMPROC(_cb), 0)
        return items

    for top_hwnd in profit_top:
        for hwnd, cls_name, _txt, _rect in _visible_children(top_hwnd):
            if cls_name == "TTimesTradesForm":
                kids = _visible_children(hwnd)
                has_balance_panel = any(k[2] == "BalanceAgentTradesPanel" for k in kids)
                if not has_balance_panel:
                    continue
                grids = [k for k in kids if k[1] == "TGridView" and k[3][2] >= 120 and k[3][3] >= 100]
                if grids:
                    best = max(grids, key=lambda g: g[3][2] * g[3][3])
                    return best[0], best[3]
    return None


def parse_two_strip_saldo_ocr(
    left_words: Sequence[Dict[str, Any]],
    right_words: Sequence[Dict[str, Any]],
    *,
    players: Sequence[str] = DEFAULT_RTD_PLAYERS,
    row_y_tolerance: int = 18,
) -> Dict[str, int]:
    """
    Combina as palavras da faixa esquerda (`Corretora`) com a faixa direita (`Vol. Qtd`)
    pela coordenada Y exata da linha. Elimina o viés de rotação (`TextAngle`) do WinRT OCR
    em tabelas largas com grande espaço vazio entre colunas e evita corte do último dígito.
    """
    if not left_words or not right_words:
        return {}

    def _group_rows(words: Sequence[Dict[str, Any]]) -> List[Tuple[float, List[Dict[str, Any]]]]:
        sorted_w = sorted(words, key=lambda it: (int(it.get("y", 0)), int(it.get("x", 0))))
        grouped: List[Tuple[float, List[Dict[str, Any]]]] = []
        for wd in sorted_w:
            cy = float(wd.get("y", 0)) + float(wd.get("h", 0)) * 0.5
            if grouped and abs(cy - grouped[-1][0]) <= row_y_tolerance:
                grouped[-1][1].append(wd)
                avg_y = sum(float(x.get("y", 0)) + float(x.get("h", 0)) * 0.5 for x in grouped[-1][1]) / len(grouped[-1][1])
                grouped[-1] = (avg_y, grouped[-1][1])
            else:
                grouped.append((cy, [wd]))
        return grouped

    l_rows = _group_rows(left_words)
    r_rows = _group_rows(right_words)
    if not l_rows or not r_rows:
        return {}

    # Ignora a linha de cabeçalho ("Corretora" / "Vol. Qtd") no topo
    min_ly = l_rows[0][0]
    header_cutoff = min_ly + row_y_tolerance * 1.2

    result: Dict[str, int] = {}
    for ly, l_words in l_rows:
        if ly <= header_cutoff:
            continue
        l_sorted = sorted(l_words, key=lambda it: int(it.get("x", 0)))
        name_txt = " ".join(str(it.get("t", "")) for it in l_sorted)
        player = match_ocr_player(name_txt, enabled_players=players)
        if player is None:
            continue

        best_r = min(r_rows, key=lambda rr: abs(rr[0] - ly), default=None)
        if best_r is None or abs(best_r[0] - ly) > row_y_tolerance:
            continue

        r_sorted = sorted(best_r[1], key=lambda it: int(it.get("x", 0)))
        r_tokens = [str(it.get("t", "")).strip() for it in r_sorted]
        joined = "".join(t for t in r_tokens if re.search(r"[\d+-]", t))
        val = parse_ptbr_signed_int(joined, allow_comma_thousands=True)
        if val is None:
            for tok in reversed(r_tokens):
                v = parse_ptbr_signed_int(tok, allow_comma_thousands=True)
                if v is not None:
                    val = v
                    break
        if val is not None:
            result[player] = val

    return result


def _capture_hwnd_halftone_bgr(
    hwnd: int,
    rect: Tuple[int, int, int, int],
    scale: int,
) -> Optional[np.ndarray]:
    """
    Captura o HWND via `PrintWindow(..., PW_RENDERFULLCONTENT=2)` + `StretchBlt(HALFTONE)`
    em RGB nativo (preservando ClearType do Windows) sem roubar foco nem tocar no Clipboard.
    Retorna array BGR `(sh, sw, 3)` uint8 ou `None`.
    """
    left, top, w, h = rect
    if w <= 0 or h <= 0:
        return None
    sw, sh = w * scale, h * scale

    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32

    hdc_screen = user32.GetDC(0)
    hdc_src = gdi32.CreateCompatibleDC(hdc_screen)
    hbmp_src = gdi32.CreateCompatibleBitmap(hdc_screen, w, h)
    old_src = gdi32.SelectObject(hdc_src, hbmp_src)
    hdc_dst = gdi32.CreateCompatibleDC(hdc_screen)
    hbmp_dst = gdi32.CreateCompatibleBitmap(hdc_screen, sw, sh)
    old_dst = gdi32.SelectObject(hdc_dst, hbmp_dst)
    try:
        ok = user32.PrintWindow(hwnd, hdc_src, 2)  # PW_RENDERFULLCONTENT
        if not ok:
            gdi32.BitBlt(hdc_src, 0, 0, w, h, hdc_screen, left, top, 0x00CC0020)
        gdi32.SetStretchBltMode(hdc_dst, 4)  # HALFTONE
        gdi32.StretchBlt(hdc_dst, 0, 0, sw, sh, hdc_src, 0, 0, w, h, 0x00CC0020)

        class _BITMAPINFOHEADER(ctypes.Structure):
            _fields_ = [
                ("biSize", wintypes.DWORD),
                ("biWidth", wintypes.LONG),
                ("biHeight", wintypes.LONG),
                ("biPlanes", wintypes.WORD),
                ("biBitCount", wintypes.WORD),
                ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD),
                ("biXPelsPerMeter", wintypes.LONG),
                ("biYPelsPerMeter", wintypes.LONG),
                ("biClrUsed", wintypes.DWORD),
                ("biClrImportant", wintypes.DWORD),
            ]

        bmi = _BITMAPINFOHEADER()
        bmi.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.biWidth = sw
        bmi.biHeight = -sh  # top-down
        bmi.biPlanes = 1
        bmi.biBitCount = 24
        bmi.biCompression = 0

        stride = ((sw * 3 + 3) // 4) * 4
        buf = ctypes.create_string_buffer(stride * sh)
        lines = gdi32.GetDIBits(hdc_dst, hbmp_dst, 0, sh, buf, ctypes.byref(bmi), 0)
        if lines <= 0:
            return None

        arr = np.frombuffer(buf.raw, dtype=np.uint8).reshape((sh, stride))
        return arr[:, : sw * 3].reshape((sh, sw, 3)).copy()
    finally:
        gdi32.SelectObject(hdc_src, old_src)
        gdi32.DeleteObject(hbmp_src)
        gdi32.DeleteDC(hdc_src)
        gdi32.SelectObject(hdc_dst, old_dst)
        gdi32.DeleteObject(hbmp_dst)
        gdi32.DeleteDC(hdc_dst)
        user32.ReleaseDC(0, hdc_screen)


class _PersistentWinRtOcr:
    """Mantém um processo PowerShell/WinRT OCR residente para latência de ~40-80ms/frame."""

    def __init__(self) -> None:
        self._proc: Optional[subprocess.Popen[str]] = None

    def start(self) -> bool:
        if os.name != "nt":
            return False
        if self._proc is not None and self._proc.poll() is None:
            return True
        try:
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            self._proc = subprocess.Popen(
                ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", _PERSISTENT_WINRT_OCR_PS],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=creationflags,
            )
            assert self._proc.stdout is not None
            ready_line = self._proc.stdout.readline()
            if not ready_line:
                self.stop()
                return False
            data = json.loads(ready_line.strip())
            return bool(data.get("ready"))
        except Exception as exc:
            logger.debug("Falha ao iniciar worker WinRT OCR: %s", exc)
            self.stop()
            return False

    def recognize_bmp(self, bmp_path: Path) -> Optional[List[Dict[str, Any]]]:
        if self._proc is None or self._proc.poll() is not None:
            if not self.start():
                return None
        assert self._proc is not None and self._proc.stdin is not None and self._proc.stdout is not None
        try:
            self._proc.stdin.write(str(bmp_path) + "\n")
            self._proc.stdin.flush()
            line = self._proc.stdout.readline()
            if not line:
                self.stop()
                return None
            payload = json.loads(line.strip())
            if not payload.get("ok"):
                return None
            words = payload.get("words")
            return words if isinstance(words, list) else []
        except Exception:
            self.stop()
            return None

    def stop(self) -> None:
        if self._proc is not None:
            try:
                if self._proc.stdin:
                    self._proc.stdin.write("__EXIT__\n")
                    self._proc.stdin.flush()
            except Exception:
                pass
            try:
                self._proc.terminate()
                self._proc.wait(timeout=1.5)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None


class ProfitSaldoOcrCollector:
    """
    Fachada isolada do coletor de players institucionais via OCR silencioso da aba `Saldo`
    do Times & Trades do Profit Pro (`Goldman`, `Merrill`, `UBS`, `JP Morgan`, `Morgan`, `BTG`).

    Garante:
      - `get_snapshot()` nunca bloqueia o loop MT5 (< 0.01ms em memória).
      - Se a aba `Saldo` não estiver aberta, minimizada ou sem leitura recente, retorna `OFFLINE`
        (permitindo fallback automático para o fluxo RTD de agressão).
    """

    def __init__(
        self,
        *,
        enabled: bool = True,
        players: Sequence[str] = DEFAULT_RTD_PLAYERS,
        poll_interval_ms: int = 1000,
        window_short_sec: float = 15.0,
        window_long_sec: float = 30.0,
        stale_timeout_sec: float = 12.0,
        scale: int = 3,
    ):
        self.enabled = bool(enabled) and (os.name == "nt")
        self.players = tuple(players)
        self.poll_interval_ms = max(400, int(poll_interval_ms))
        self.window_short_sec = float(window_short_sec)
        self.window_long_sec = float(window_long_sec)
        self.stale_timeout_sec = max(5.0, float(stale_timeout_sec))
        self.scale = max(2, min(4, int(scale)))

        self._window = PlayerSaldoWindow(
            players=self.players,
            window_short_sec=self.window_short_sec,
            window_long_sec=self.window_long_sec,
        )
        self._latest_snapshot: RtdSnapshot = RtdSnapshot(rtd_status="OFFLINE")
        self._running = False
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        tmp_dir = Path(tempfile.gettempdir())
        pid = os.getpid()
        # Ring buffer de 8 pares de BMP: evita qualquer colisão transitória com antivírus/Windows Defender
        self._bmp_pairs = tuple(
            (tmp_dir / f"profit_saldo_ocr_{pid}_l{i}.bmp", tmp_dir / f"profit_saldo_ocr_{pid}_r{i}.bmp")
            for i in range(8)
        )
        self._bmp_idx = 0
        self._consecutive_failures = 0
        self._consecutive_missing_hwnd = 0

    def _write_bmp_pair_resilient(
        self,
        left_crop: np.ndarray,
        right_crop: np.ndarray,
    ) -> Tuple[Path, Path]:
        """Grava o par (left, right) no próximo slot livre do ring buffer, tolerando lock transitório."""
        last_exc: Optional[Exception] = None
        n_slots = len(self._bmp_pairs)
        for _ in range(min(4, n_slots)):
            left_bmp, right_bmp = self._bmp_pairs[self._bmp_idx % n_slots]
            self._bmp_idx += 1
            try:
                _write_bgr_bmp(left_bmp, left_crop)
                _write_bgr_bmp(right_bmp, right_crop)
                return left_bmp, right_bmp
            except OSError as exc:
                last_exc = exc
                continue
        assert last_exc is not None
        raise last_exc

    def _record_transient_failure(self, reason: str, *, threshold: int = 5) -> None:
        """
        Não derruba um snapshot ONLINE válido em 1 falha transitória de captura/IO/OCR.
        Só transita para OFFLINE após `threshold` falhas consecutivas (além da expiração
        automática garantida por `stale_timeout_sec` em `get_snapshot()`).
        """
        self._consecutive_failures += 1
        logger.debug(
            "[PROFIT SALDO OCR] Falha transitória (%d/%d): %s",
            self._consecutive_failures,
            threshold,
            reason,
        )
        if self._latest_snapshot.rtd_status != "ONLINE" or self._consecutive_failures >= threshold:
            self._latest_snapshot = RtdSnapshot(
                rtd_status="OFFLINE",
                error_message=reason,
            )

    def start(self) -> bool:
        if not self.enabled or self._running:
            return False
        self._stop_event.clear()
        self._running = True
        self._thread = threading.Thread(
            target=self._worker_loop,
            name="ProfitSaldoOcrWorker",
            daemon=True,
        )
        self._thread.start()
        return True

    def _worker_loop(self) -> None:
        ocr = _PersistentWinRtOcr()
        poll_sec = self.poll_interval_ms / 1000.0
        cached_target: Optional[Tuple[int, Tuple[int, int, int, int]]] = None
        last_discover = 0.0

        try:
            while not self._stop_event.is_set():
                now_mono = time.monotonic()
                if cached_target is None or (now_mono - last_discover) >= 3.0:
                    cached_target = _find_profit_saldo_grid_hwnd()
                    last_discover = now_mono

                if cached_target is None:
                    self._consecutive_missing_hwnd += 1
                    if self._latest_snapshot.rtd_status != "ONLINE" or self._consecutive_missing_hwnd >= 3:
                        self._latest_snapshot = RtdSnapshot(
                            rtd_status="OFFLINE",
                            error_message="Aba Saldo do Times & Trades não encontrada no Profit",
                        )
                    self._stop_event.wait(max(poll_sec, 1.5))
                    continue

                self._consecutive_missing_hwnd = 0
                hwnd, rect = cached_target
                try:
                    arr = _capture_hwnd_halftone_bgr(hwnd, rect, self.scale)
                    if arr is None or arr.size == 0:
                        cached_target = None
                        self._record_transient_failure(
                            "Falha na captura silenciosa PrintWindow da aba Saldo",
                            threshold=4,
                        )
                        self._stop_event.wait(poll_sec)
                        continue

                    sh, sw, _ = arr.shape
                    # Recorte em 2 faixas estreitas (Corretora à esquerda + Vol. Qtd à direita com margem):
                    # elimina rotação espúria (TextAngle ~2.4°) e corte do último dígito à direita.
                    pad = np.full((sh, 20 * self.scale, 3), 38, dtype=np.uint8)
                    left_crop = np.concatenate([pad, arr[:, : max(120, int(sw * 0.48)), :], pad], axis=1)
                    right_start = max(int(sw * 0.55), sw - 105 * self.scale)
                    right_crop = np.concatenate([pad, arr[:, right_start:, :], pad], axis=1)

                    left_bmp, right_bmp = self._write_bmp_pair_resilient(left_crop, right_crop)

                    left_words = ocr.recognize_bmp(left_bmp)
                    right_words = ocr.recognize_bmp(right_bmp)
                    if left_words is None or right_words is None:
                        self._record_transient_failure("WinRT OCR indisponível", threshold=4)
                    else:
                        balances = parse_two_strip_saldo_ocr(
                            left_words,
                            right_words,
                            players=self.players,
                            row_y_tolerance=int(6 * self.scale),
                        )
                        if balances:
                            self._consecutive_failures = 0
                            self._latest_snapshot = self._window.ingest_balances(balances)
                        else:
                            cached_target = None
                            self._record_transient_failure(
                                "Nenhum player reconhecido na aba Saldo",
                                threshold=5,
                            )
                except Exception as exc:
                    self._record_transient_failure(f"Erro OCR Saldo: {exc}", threshold=5)

                self._stop_event.wait(poll_sec)
        finally:
            ocr.stop()
            for pair in self._bmp_pairs:
                for bp in pair:
                    try:
                        bp.unlink(missing_ok=True)
                    except Exception:
                        pass

    def get_snapshot(self, now_epoch: Optional[float] = None) -> RtdSnapshot:
        """Leitura O(1) não-bloqueante em RAM. Nunca espera OCR nem Profit."""
        if not self.enabled:
            return RtdSnapshot(rtd_status="OFFLINE")
        snap = self._latest_snapshot
        if snap.rtd_status != "ONLINE":
            return snap
        now_t = float(time.time() if now_epoch is None else now_epoch)
        if snap.updated_at_epoch > 0.0 and (now_t - snap.updated_at_epoch) > self.stale_timeout_sec:
            return RtdSnapshot(
                rtd_status="OFFLINE",
                error_message="Snapshot Saldo OCR expirado (stale)",
            )
        return snap

    def stop(self) -> None:
        self._running = False
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.5)
        self._latest_snapshot = RtdSnapshot(rtd_status="OFFLINE")
