"""Segunda opinión en sombra.

Un modelo de NVIDIA (Nemotron, API compatible con OpenAI) revisa cada pick
ya producido y deja un veredicto: agree, disagree o unsure. El veredicto
solo se guarda. No bloquea, no cambia el pick, el stake, el orden ni la banca.

Sin NVIDIA_API_KEY, o si la API falla, hace timeout o limita la cuota, se
anota un aviso y el resto de la app sigue igual.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

log = logging.getLogger("mlb.segunda_opinion")

NVIDIA_CHAT_URL = "https://integrate.api.nvidia.com/v1/chat/completions"
# Catálogo público de integrate.api.nvidia.com (dic 2026): free endpoint de chat.
DEFAULT_MODEL = "nvidia/nemotron-3.5-bolt-e4b"
DEFAULT_TIMEOUT = 12.0
MAX_POR_LLAMADA = 12
_VEREDICTOS = ("agree", "disagree", "unsure")
_ETIQUETAS = {
    "agree": "De acuerdo",
    "disagree": "En desacuerdo",
    "unsure": "No seguro",
}
_ALIAS = {
    "agree": "agree",
    "acuerdo": "agree",
    "de_acuerdo": "agree",
    "de acuerdo": "agree",
    "a_favor": "agree",
    "a favor": "agree",
    "disagree": "disagree",
    "desacuerdo": "disagree",
    "en_desacuerdo": "disagree",
    "en desacuerdo": "disagree",
    "en_contra": "disagree",
    "en contra": "disagree",
    "unsure": "unsure",
    "no_seguro": "unsure",
    "no seguro": "unsure",
    "duda": "unsure",
    "incierto": "unsure",
    "inseguro": "unsure",
}

_guard = threading.Lock()
_intentos: set[tuple[str, str]] = set()
_aviso_sin_clave = False


def reiniciar_estado_local() -> None:
    """Limpia avisos e intentos de este proceso. No toca la base ni los picks."""
    global _aviso_sin_clave
    with _guard:
        _intentos.clear()
        _aviso_sin_clave = False


def modelo_nvidia() -> str:
    elegido = (os.environ.get("NVIDIA_MODEL") or "").strip()
    return elegido or DEFAULT_MODEL


def _api_key() -> str:
    return (os.environ.get("NVIDIA_API_KEY") or "").strip()


def _aviso(mensaje: str) -> None:
    log.warning("%s", mensaje)


def _avisar_sin_clave() -> None:
    global _aviso_sin_clave
    with _guard:
        if _aviso_sin_clave:
            return
        _aviso_sin_clave = True
    _aviso(
        "Falta NVIDIA_API_KEY. La segunda opinión no corre y los picks siguen igual."
    )


def _timeout(n_picks: int) -> float:
    raw = (os.environ.get("NVIDIA_TIMEOUT_SEC") or "").strip()
    if raw:
        try:
            base = float(raw)
        except ValueError:
            base = DEFAULT_TIMEOUT
    else:
        base = DEFAULT_TIMEOUT + max(0, int(n_picks) - 1) * 1.0
    if not math.isfinite(base):
        base = DEFAULT_TIMEOUT
    return max(3.0, min(20.0, base))


def _data_dir(data_dir: Path | None) -> Path:
    if data_dir is not None:
        return Path(data_dir)
    return Path(os.environ.get("DATA_DIR", "."))


def _store(data_dir: Path | None):
    from memoria_store import abrir

    return abrir(_data_dir(data_dir))


def _clip(texto: Any, n: int) -> str:
    limpio = " ".join(str(texto or "").split())
    return limpio[:n]


def _primero(juego: dict | None, pred: dict | None, clave: str) -> Any:
    if isinstance(juego, dict) and juego.get(clave) not in (None, "", [], {}):
        return juego.get(clave)
    if isinstance(pred, dict):
        return pred.get(clave)
    return None


def _clima_txt(bloque: Any) -> str:
    if not isinstance(bloque, dict) or not bloque.get("ok"):
        return "Clima: sin datos"
    if bloque.get("es_domo"):
        return "Domo: sin viento"
    if bloque.get("motivo"):
        return _clip(bloque.get("motivo"), 220)
    partes = []
    if bloque.get("temp_f") is not None:
        partes.append(f"{bloque.get('temp_f')} F")
    if bloque.get("viento_mph") is not None:
        partes.append(f"viento {bloque.get('viento_mph')} mph")
    if bloque.get("humedad") is not None:
        partes.append(f"humedad {bloque.get('humedad')}%")
    return _clip(" · ".join(partes) or "Clima: sin detalle", 220)


def _texto_modulo(nombre: str, funcion: str, bloque: Any, max_len: int, vacio: str) -> str:
    try:
        modulo = __import__(nombre, fromlist=[funcion])
        texto = getattr(modulo, funcion)(bloque if isinstance(bloque, dict) else None, max_len)
        return _clip(texto, max_len)
    except TypeError:
        try:
            modulo = __import__(nombre, fromlist=[funcion])
            texto = getattr(modulo, funcion)(bloque if isinstance(bloque, dict) else None)
            return _clip(texto, max_len)
        except Exception:
            return vacio
    except Exception:
        return vacio


def _num(value: Any) -> float | None:
    try:
        if value is None or value == "":
            return None
        n = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(n):
        return None
    return n


def _ficha(pred: dict, juego: dict | None) -> dict[str, Any]:
    """Contexto que la app ya tiene. No consulta la red."""
    gid = str(pred.get("game_id") or (juego or {}).get("id") or "")
    cuota_congelada = _num(pred.get("odds"))
    cuota_actual = _num((juego or {}).get("odds")) if isinstance(juego, dict) else None
    ficha: dict[str, Any] = {
        "game_id": gid,
        "visitante": _primero(juego, pred, "visitante"),
        "home": _primero(juego, pred, "home"),
        "pick": pred.get("pick"),
        "cuota_congelada": cuota_congelada,
        "cuota_actual": cuota_actual,
        "cuota_americana": _primero(juego, pred, "odds_american"),
        "movimiento_linea_pct": _primero(juego, pred, "linea_movimiento_pct"),
        "edge": _primero(pred, juego, "edge") if pred.get("edge") is not None else (juego or {}).get("edge"),
        "prob_pick": pred.get("probPick"),
        "pitcher_visitante": _primero(juego, pred, "pitcherAway"),
        "pitcher_local": _primero(juego, pred, "pitcherHome"),
        "casa": _primero(juego, pred, "casa_momio") or _primero(juego, pred, "lineas_fuente"),
        "clima": _clima_txt(_primero(juego, pred, "clima")),
        "lesiones": _texto_modulo(
            "lesiones", "texto_para_ia", _primero(juego, pred, "lesiones"), 320, "Lesiones: sin datos"
        ),
        "lineup": _texto_modulo(
            "lineup_scratch",
            "texto_para_ia",
            _primero(juego, pred, "scratch_lineup"),
            280,
            "Lineup/scratch: sin datos",
        ),
        "humanos": _texto_modulo(
            "factores_humanos",
            "texto_para_ia",
            _primero(juego, pred, "factores_humanos"),
            280,
            "Factores humanos: sin datos",
        ),
        "historico": _texto_modulo(
            "historico_oficial",
            "texto_para_ia",
            _primero(juego, pred, "historico_oficial"),
            280,
            "Historial oficial: sin datos",
        ),
        "motivo_del_modelo": _clip(pred.get("motivo_apuesta"), 240),
    }
    return {k: v for k, v in ficha.items() if v not in (None, "", [], {})}


def _system_prompt() -> str:
    return (
        "Eres el revisor en sombra de Quantium MLB. No apuestas y no cambias "
        "el pick, el stake ni el orden. Haces de abogado del diablo sobre picks "
        "que YA se produjeron. Usa solo el contexto (lesiones tardías, cambio de "
        "abridor, lineup, clima y viento, si la cuota ya se movió, edge). "
        "Responde únicamente JSON válido, sin markdown. "
        "Un juego: {\"verdict\":\"agree|disagree|unsure\",\"confidence\":0.5,\"reason\":\"frase\"}. "
        "Varios: {\"reviews\":[{\"game_id\":\"...\",\"verdict\":\"agree|disagree|unsure\","
        "\"confidence\":0.5,\"reason\":\"frase\"}]}. "
        "agree = el pick se sostiene. disagree = el contexto lo debilita. "
        "unsure = falta dato o está mezclado. confidence es un número de 0 a 1. "
        "reason en español, una frase, máximo 240 caracteres. "
        "No propongas otro pick ni otro stake."
    )


def _contenido_mensaje(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        partes: list[str] = []
        for parte in content:
            if isinstance(parte, str):
                partes.append(parte)
            elif isinstance(parte, dict):
                partes.append(str(parte.get("text") or parte.get("content") or ""))
        return "\n".join(partes)
    return ""


def _limpiar_texto(texto: str) -> str:
    sin_think = re.sub(r"<think>.*?</think>", "", texto or "", flags=re.S | re.I)
    sin_think = sin_think.strip()
    if sin_think.startswith("```"):
        sin_think = re.sub(r"^```(?:json)?", "", sin_think, flags=re.I).strip()
        sin_think = re.sub(r"```$", "", sin_think).strip()
    return sin_think


def _extraer_json(texto: str) -> dict | None:
    limpio = _limpiar_texto(texto)
    if not limpio:
        return None
    candidatos = [limpio]
    inicio = limpio.find("{")
    fin = limpio.rfind("}")
    if inicio >= 0 and fin > inicio:
        candidatos.append(limpio[inicio : fin + 1])
    for candidato in candidatos:
        try:
            data = json.loads(candidato)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            return data
    return None


def _veredicto(raw: Any) -> str | None:
    texto = " ".join(str(raw or "").strip().lower().replace("-", " ").replace("_", " ").split())
    compacto = texto.replace(" ", "_")
    return _ALIAS.get(texto) or _ALIAS.get(compacto)


def _confianza(raw: Any) -> float | None:
    if isinstance(raw, str):
        raw = raw.strip().rstrip("%")
    try:
        n = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(n):
        return None
    if 1.0 < n <= 100.0:
        n = n / 100.0
    if n < 0.0 or n > 1.0:
        return None
    return round(n, 4)


def _parsear(texto: str, esperados: set[str]) -> list[dict[str, Any]]:
    data = _extraer_json(texto)
    if not data:
        return []
    if any(k in data for k in ("verdict", "veredicto")):
        crudos = [data]
    else:
        crudos = data.get("reviews") or data.get("veredictos") or data.get("picks") or []
    if not isinstance(crudos, list):
        return []
    salida: list[dict[str, Any]] = []
    vistos: set[str] = set()
    for item in crudos:
        if not isinstance(item, dict):
            continue
        gid = str(item.get("game_id") or item.get("id") or "").strip()
        if not gid and len(esperados) == 1:
            gid = next(iter(esperados))
        if gid not in esperados or gid in vistos:
            continue
        verdict = _veredicto(item.get("verdict") if "verdict" in item else item.get("veredicto"))
        confianza = _confianza(
            item.get("confidence") if "confidence" in item else item.get("confianza")
        )
        if verdict is None or confianza is None:
            continue
        motivo = item.get("reason")
        if motivo is None:
            motivo = item.get("motivo") or item.get("razon") or item.get("razón")
        razon = _clip(motivo, 400) or "sin motivo"
        salida.append(
            {"game_id": gid, "verdict": verdict, "confidence": confianza, "reason": razon}
        )
        vistos.add(gid)
    return salida


def _llamar(fichas: list[dict[str, Any]]) -> list[dict[str, Any]]:
    key = _api_key()
    if not key or not fichas:
        return []
    modelo = modelo_nvidia()
    timeout = _timeout(len(fichas))
    user = (
        "Revisa estos picks ya congelados. No los modifiques.\n"
        + json.dumps(fichas, ensure_ascii=False)
    )
    payload = {
        "model": modelo,
        "temperature": 0.2,
        "max_tokens": min(900, 160 * len(fichas)),
        "stream": False,
        "chat_template_kwargs": {"enable_thinking": False},
        "messages": [
            {"role": "system", "content": _system_prompt()},
            {"role": "user", "content": user},
        ],
    }
    try:
        respuesta = requests.post(
            NVIDIA_CHAT_URL,
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            json=payload,
            timeout=timeout,
        )
    except requests.Timeout:
        _aviso("NVIDIA no respondió a tiempo. Los picks siguen igual.")
        return []
    except requests.RequestException as exc:
        _aviso(f"NVIDIA no disponible ({type(exc).__name__}). Los picks siguen igual.")
        return []
    except Exception as exc:
        _aviso(
            "Segunda opinión falló "
            f"({type(exc).__name__}: {_clip(exc, 160)}). Los picks siguen igual."
        )
        return []

    if respuesta.status_code == 429:
        _aviso("NVIDIA limitó la segunda opinión (HTTP 429). Los picks siguen igual.")
        return []
    if respuesta.status_code != 200:
        detalle = _clip(getattr(respuesta, "text", "") or "", 120)
        _aviso(
            f"NVIDIA respondió HTTP {respuesta.status_code}. Los picks siguen igual. {detalle}"
        )
        return []
    try:
        cuerpo = respuesta.json()
    except ValueError:
        _aviso("NVIDIA no devolvió JSON. Los picks siguen igual.")
        return []
    choices = cuerpo.get("choices") if isinstance(cuerpo, dict) else None
    if not choices:
        _aviso("NVIDIA no devolvió un veredicto. Los picks siguen igual.")
        return []
    mensaje = (choices[0] or {}).get("message") or {}
    texto = _contenido_mensaje(mensaje.get("content"))
    if not texto.strip():
        texto = _contenido_mensaje(
            mensaje.get("reasoning_content") or mensaje.get("reasoning")
        )
    esperados = {str(f.get("game_id")) for f in fichas if f.get("game_id")}
    parseados = _parsear(texto, esperados)
    if not parseados:
        _aviso("No se pudo leer el veredicto de NVIDIA. Los picks siguen igual.")
    return parseados


def revisar_predicciones_del_dia(
    dia: dict | None,
    juegos: list | None = None,
    *,
    solo_game_ids: set[str] | None = None,
    data_dir: Path | None = None,
) -> int:
    """Una llamada como máximo por tanda de picks sin veredicto.

    No escribe el documento de memoria y no modifica `dia`, `juegos` ni los picks.
    """
    if not _api_key():
        _avisar_sin_clave()
        return 0
    if not isinstance(dia, dict):
        return 0
    fecha = str(dia.get("fecha") or "").strip()
    if not fecha:
        _aviso("Segunda opinión omitida: el día no tiene fecha. Los picks siguen igual.")
        return 0

    por_id: dict[str, dict] = {}
    for juego in juegos or []:
        if isinstance(juego, dict) and juego.get("id") is not None:
            por_id[str(juego.get("id"))] = juego

    filtro = {str(g) for g in solo_game_ids} if solo_game_ids is not None else None
    candidatos: list[tuple[str, dict, dict | None]] = []
    for pred in list(dia.get("predicciones") or []):
        if not isinstance(pred, dict):
            continue
        gid = str(pred.get("game_id") or "").strip()
        pick = str(pred.get("pick") or "").strip()
        if not gid or not pick:
            continue
        if filtro is not None and gid not in filtro:
            continue
        candidatos.append((gid, pred, por_id.get(gid)))
    if not candidatos:
        return 0

    with _guard:
        ya: set[str] = set()
        try:
            for fila in _store(data_dir).listar_segunda_opinion():
                if str(fila.get("fecha") or "") == fecha:
                    ya.add(str(fila.get("game_id") or ""))
        except Exception as exc:
            _aviso(
                "No se pudo leer la segunda opinión "
                f"({type(exc).__name__}). Los picks siguen igual."
            )
            return 0
        pendientes = []
        for gid, pred, juego in candidatos:
            clave = (fecha, gid)
            if gid in ya or clave in _intentos:
                _intentos.add(clave)
                continue
            pendientes.append((gid, pred, juego))
        pendientes = pendientes[:MAX_POR_LLAMADA]
        if not pendientes:
            return 0
        for gid, _pred, _juego in pendientes:
            _intentos.add((fecha, gid))
        fichas = [_ficha(pred, juego) for _gid, pred, juego in pendientes]
        meta = {
            gid: {
                "visitante": pred.get("visitante"),
                "home": pred.get("home"),
                "pick": pred.get("pick"),
            }
            for gid, pred, _juego in pendientes
        }

    try:
        veredictos = _llamar(fichas)
    except Exception as exc:
        _aviso(
            "Segunda opinión falló "
            f"({type(exc).__name__}: {_clip(exc, 160)}). Los picks siguen igual."
        )
        return 0
    if not veredictos:
        return 0

    ahora = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    modelo = modelo_nvidia()
    filas = []
    for item in veredictos:
        pred = meta.get(item["game_id"]) or {}
        filas.append(
            {
                "fecha": fecha,
                "game_id": item["game_id"],
                "visitante": _clip(pred.get("visitante"), 80),
                "home": _clip(pred.get("home"), 80),
                "pick": _clip(pred.get("pick"), 200),
                "verdict": item["verdict"],
                "confidence": item["confidence"],
                "reason": item["reason"],
                "model": _clip(modelo, 120),
                "creado_en": ahora,
            }
        )
    try:
        return _store(data_dir).guardar_segunda_opinion(filas)
    except Exception as exc:
        _aviso(
            "No se pudo guardar la segunda opinión "
            f"({type(exc).__name__}). Los picks siguen igual."
        )
        return 0


def _profit_y_stake(pred: dict) -> tuple[float, float] | None:
    bruto = pred.get("stake_virtual")
    stake = _num(bruto) if bruto not in (None, "") else 0.0
    if stake is None or stake < 0:
        stake = 0.0
    if pred.get("profit") is not None:
        profit = _num(pred.get("profit"))
        if profit is None:
            return None
        return profit, stake
    if pred.get("resultado") == "fallo":
        return round(-stake, 2), stake
    odds = _num(pred.get("odds"))
    if odds is None or odds <= 1.0:
        return None
    return round(stake * (odds - 1.0), 2), stake


def _bloque(ganadas: int, perdidas: int, profit: float, stake: float, verdict: str) -> dict[str, Any]:
    n = ganadas + perdidas
    win = round(100.0 * ganadas / n, 1) if n else 0.0
    roi = round(100.0 * profit / stake, 1) if stake > 0 else None
    return {
        "verdict": verdict,
        "etiqueta": _ETIQUETAS[verdict],
        "n": n,
        "ganadas": ganadas,
        "perdidas": perdidas,
        "record": f"{ganadas}-{perdidas}",
        "win_rate": win,
        "profit": round(profit, 2),
        "stake": round(stake, 2),
        "roi_pct": roi,
    }


def comparar(memoria: dict | None, filas: list[dict] | None) -> dict[str, Any]:
    """Win rate y ROI de papel de los picks liquidados, partido por veredicto.

    El profit es el que el pick ya tiene guardado. No recalcula stakes.
    """
    grupos = {v: {"ganadas": 0, "perdidas": 0, "profit": 0.0, "stake": 0.0} for v in _VEREDICTOS}
    indice: dict[tuple[str, str], dict] = {}
    for fila in filas or []:
        if not isinstance(fila, dict):
            continue
        verdict = str(fila.get("verdict") or "")
        if verdict not in grupos:
            continue
        indice[(str(fila.get("fecha") or ""), str(fila.get("game_id") or ""))] = fila

    pendientes = 0
    sin_pick = 0
    usados: set[tuple[str, str]] = set()
    for dia in (memoria or {}).get("dias") or []:
        if not isinstance(dia, dict):
            continue
        fecha = str(dia.get("fecha") or "")
        for pred in dia.get("predicciones") or []:
            if not isinstance(pred, dict):
                continue
            clave = (fecha, str(pred.get("game_id") or ""))
            fila = indice.get(clave)
            if fila is None:
                continue
            usados.add(clave)
            if pred.get("estado") != "liquidado" or pred.get("resultado") not in (
                "acierto",
                "fallo",
            ):
                pendientes += 1
                continue
            priced = _profit_y_stake(pred)
            if priced is None:
                continue
            profit, stake = priced
            acc = grupos[str(fila["verdict"])]
            if pred.get("resultado") == "acierto":
                acc["ganadas"] += 1
            else:
                acc["perdidas"] += 1
            acc["profit"] += profit
            acc["stake"] += stake

    for clave, fila in indice.items():
        if clave not in usados and str(fila.get("verdict") or "") in grupos:
            sin_pick += 1

    bloques = {
        verdict: _bloque(
            int(acc["ganadas"]),
            int(acc["perdidas"]),
            acc["profit"],
            acc["stake"],
            verdict,
        )
        for verdict, acc in grupos.items()
    }
    liquidadas = sum(b["n"] for b in bloques.values())
    return {
        **bloques,
        "liquidadas": liquidadas,
        "pendientes": pendientes,
        "sin_pick": sin_pick,
        "nota": (
            "ROI de papel con el profit y el stake virtual ya guardados en el pick. "
            "El veredicto no entra a la banca ni cambia el stake."
        ),
    }


def _unir_recientes(memoria: dict | None, filas: list[dict]) -> list[dict[str, Any]]:
    preds: dict[tuple[str, str], dict] = {}
    for dia in (memoria or {}).get("dias") or []:
        if not isinstance(dia, dict):
            continue
        fecha = str(dia.get("fecha") or "")
        for pred in dia.get("predicciones") or []:
            if isinstance(pred, dict):
                preds[(fecha, str(pred.get("game_id") or ""))] = pred
    salida = []
    for fila in filas:
        if not isinstance(fila, dict):
            continue
        pred = preds.get((str(fila.get("fecha") or ""), str(fila.get("game_id") or ""))) or {}
        salida.append(
            {
                "fecha": fila.get("fecha"),
                "game_id": fila.get("game_id"),
                "visitante": fila.get("visitante"),
                "home": fila.get("home"),
                "pick": fila.get("pick"),
                "verdict": fila.get("verdict"),
                "etiqueta": _ETIQUETAS.get(str(fila.get("verdict") or ""), fila.get("verdict")),
                "confidence": fila.get("confidence"),
                "reason": fila.get("reason"),
                "model": fila.get("model"),
                "creado_en": fila.get("creado_en"),
                "resultado": pred.get("resultado"),
                "estado": pred.get("estado"),
                "profit": pred.get("profit"),
            }
        )
    return salida


def informe_publico(memoria: dict | None, *, data_dir: Path | None = None) -> dict[str, Any]:
    """Lectura para el panel y GET /api/segunda-opinion. No llama a NVIDIA."""
    aviso = None
    try:
        filas = _store(data_dir).listar_segunda_opinion()
    except Exception as exc:
        _aviso(f"No se pudo leer la segunda opinión ({type(exc).__name__}).")
        filas = []
        aviso = "No se pudo leer la segunda opinión."
    comparacion = comparar(memoria, filas)
    return {
        "ok": True,
        "modo": "sombra",
        "afecta_picks": False,
        "modelo": modelo_nvidia(),
        "clave_configurada": bool(_api_key()),
        "aviso": aviso,
        "comparacion": comparacion,
        "veredictos": _unir_recientes(memoria, filas)[:40],
    }
