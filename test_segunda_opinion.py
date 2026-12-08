"""Segunda opinión en sombra: se registra y no mueve el pick."""

from __future__ import annotations

import copy
import json
import logging
import sqlite3
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import requests
from fastapi.testclient import TestClient

import servidor_mlb as srv
import segunda_opinion as so
from memoria_store import SqliteStore

TZ = ZoneInfo("America/Puerto_Rico")
CFG = {
    "timezone": "America/Puerto_Rico",
    "temporada_mlb": 2026,
    "stake_por_juego": 3,
    "minutos_antes_juego": 60,
    "ventanas_congelacion": [90, 60, 30, 10],
    "estrategia": {},
    "usar_mente": False,
}


class _Resp:
    def __init__(self, status, payload):
        self.status_code = status
        self._payload = payload
        if isinstance(payload, str):
            self.text = payload
        else:
            self.text = json.dumps(payload)

    def json(self):
        if isinstance(self._payload, str):
            return json.loads(self._payload)
        return self._payload


def _chat(content: str, status: int = 200) -> _Resp:
    return _Resp(
        status,
        {"choices": [{"message": {"role": "assistant", "content": content}}]},
    )


def _juego(gid, mins, ahora, estado="PROGRAMADO", pick="Home ML", odds=1.8):
    inicio = ahora + timedelta(minutes=mins)
    return {
        "id": gid,
        "estado": estado,
        "visitante": "Away",
        "home": "Home",
        "pick": pick,
        "probPick": 61,
        "odds": odds,
        "odds_american": -125,
        "edge": 4.5,
        "inicio_juego": inicio.isoformat(),
        "lineas_fuente": "draftkings",
        "pitcherAway": "Visita SP",
        "pitcherHome": "Local SP",
        "clima": {"ok": True, "temp_f": 78, "viento_mph": 16, "motivo": "viento 16 mph"},
        "lesiones": {"ok": True, "resumen": "sin bajas nuevas"},
    }


def _aislar_registro(monkeypatch, mem, juegos):
    monkeypatch.setattr(srv, "cargar_memoria", lambda: mem)
    monkeypatch.setattr(srv, "guardar_memoria", lambda m: mem.update(m) or m)
    monkeypatch.setattr(srv, "cargar_config", lambda: dict(CFG))
    monkeypatch.setattr(srv, "generar_briefing_juego", lambda *_a, **_k: {"ok": True})
    monkeypatch.setattr(srv, "mente_conclusion", lambda *_a, **_k: {"ok": True})
    monkeypatch.setattr(srv, "actualizar_clv_registro", lambda *_a, **_k: None)
    monkeypatch.setattr(srv, "apostable_con_mercado", lambda *_a, **_k: False)
    monkeypatch.setattr(srv, "tiene_cuota_mercado", lambda *_a, **_k: True)
    monkeypatch.setattr(srv, "stake_virtual_prediccion", lambda *_a, **_k: 3.0)
    monkeypatch.setattr(srv, "obtener_juegos_fecha", lambda *_a, **_k: juegos)


def test_modelo_por_defecto_es_el_de_catalogo(monkeypatch):
    monkeypatch.delenv("NVIDIA_MODEL", raising=False)
    assert so.DEFAULT_MODEL == "nvidia/nemotron-3.5-bolt-e4b"
    assert so.modelo_nvidia() == so.DEFAULT_MODEL
    assert so.NVIDIA_CHAT_URL == "https://integrate.api.nvidia.com/v1/chat/completions"
    monkeypatch.setenv("NVIDIA_MODEL", "nvidia/nemotron-3-ultra-550b-a55b")
    assert so.modelo_nvidia() == "nvidia/nemotron-3-ultra-550b-a55b"


def test_sin_clave_no_llama_y_el_pick_queda_igual(monkeypatch, caplog):
    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)

    def _prohibido(*_a, **_k):
        raise AssertionError("no debe llamar a NVIDIA")

    monkeypatch.setattr(so.requests, "post", _prohibido)
    pred = {
        "game_id": "g1",
        "pick": "Home ML",
        "odds": 1.91,
        "edge": 3,
        "stake_virtual": 5,
    }
    antes = copy.deepcopy(pred)
    dia = {"fecha": "2026-08-01", "predicciones": [pred]}
    with caplog.at_level(logging.WARNING, logger="mlb.segunda_opinion"):
        assert so.revisar_predicciones_del_dia(dia, [pred]) == 0
        assert so.revisar_predicciones_del_dia(dia, [pred]) == 0
    assert pred == antes
    avisos = [r.message for r in caplog.records if "NVIDIA_API_KEY" in r.message]
    assert len(avisos) == 1


def test_timeout_429_y_json_roto_no_rompen_el_pick(monkeypatch, caplog):
    monkeypatch.setenv("NVIDIA_API_KEY", "k-test")
    pred = {"game_id": "g1", "visitante": "A", "home": "B", "pick": "B ML", "odds": 2.1, "edge": 6}
    antes = copy.deepcopy(pred)
    dia = {"fecha": "2026-08-02", "predicciones": [pred]}

    def _timeout(*_a, **_k):
        raise requests.Timeout("lento")

    monkeypatch.setattr(so.requests, "post", _timeout)
    with caplog.at_level(logging.WARNING, logger="mlb.segunda_opinion"):
        assert so.revisar_predicciones_del_dia(dia) == 0
    assert pred == antes
    assert any("tiempo" in r.message for r in caplog.records)

    so.reiniciar_estado_local()
    monkeypatch.setattr(so.requests, "post", lambda *_a, **_k: _Resp(429, {"error": "slow down"}))
    assert so.revisar_predicciones_del_dia(dia) == 0
    assert pred == antes

    so.reiniciar_estado_local()
    monkeypatch.setattr(
        so.requests, "post", lambda *_a, **_k: _chat("no es json, lo siento")
    )
    assert so.revisar_predicciones_del_dia(dia) == 0
    assert pred == antes
    assert SqliteStore(srv.DATA_DIR / "memoria.sqlite").listar_segunda_opinion() == []


def test_un_lote_guarda_veredicto_sin_tocar_el_pick(monkeypatch):
    monkeypatch.setenv("NVIDIA_API_KEY", "k-test")
    monkeypatch.setenv("NVIDIA_MODEL", "nvidia/nemotron-3.5-bolt-e4b")
    pred = {
        "game_id": "g9",
        "visitante": "NYY",
        "home": "BOS",
        "pick": "BOS ML",
        "odds": 1.87,
        "edge": 2.2,
        "stake_virtual": 5,
        "clima": {"ok": True, "motivo": "viento 18 mph hacia afuera"},
        "lesiones": {"ok": True, "resumen": "abridor dudoso"},
    }
    antes = copy.deepcopy(pred)
    dia = {"fecha": "2026-08-03", "predicciones": [pred]}
    llamadas = []

    def _post(url, headers=None, json=None, timeout=None):
        llamadas.append({"url": url, "headers": headers, "json": json, "timeout": timeout})
        return _chat(
            "```json\n"
            "<think>pienso</think>"
            '{"veredicto":"en desacuerdo","confianza":"80%","motivo":"el viento ya se movió"}'
            "\n```"
        )

    monkeypatch.setattr(so.requests, "post", _post)
    assert so.revisar_predicciones_del_dia(dia, [pred]) == 1
    assert pred == antes
    assert so.revisar_predicciones_del_dia(dia, [pred]) == 0
    assert len(llamadas) == 1
    enviada = llamadas[0]
    assert enviada["url"] == so.NVIDIA_CHAT_URL
    assert enviada["headers"]["Authorization"] == "Bearer k-test"
    assert "k-test" not in json.dumps(enviada["json"])
    assert enviada["json"]["model"] == "nvidia/nemotron-3.5-bolt-e4b"
    assert enviada["json"]["stream"] is False
    assert enviada["json"]["chat_template_kwargs"]["enable_thinking"] is False
    assert "viento 18 mph" in enviada["json"]["messages"][1]["content"]
    assert enviada["timeout"] == 12.0

    filas = SqliteStore(srv.DATA_DIR / "memoria.sqlite").listar_segunda_opinion()
    assert len(filas) == 1
    assert filas[0]["verdict"] == "disagree"
    assert filas[0]["confidence"] == 0.8
    assert filas[0]["reason"] == "el viento ya se movió"
    assert filas[0]["model"] == "nvidia/nemotron-3.5-bolt-e4b"
    assert filas[0]["pick"] == "BOS ML"
    assert pred == antes


def test_tabla_nueva_no_pisa_el_documento(tmp_path):
    path = tmp_path / "vieja.sqlite"
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE memoria_documento (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            documento TEXT NOT NULL,
            revision INTEGER NOT NULL,
            actualizado_en TEXT NOT NULL
        );
        INSERT INTO memoria_documento (id, documento, revision, actualizado_en)
        VALUES (1, '{"capital": 100, "dias": []}', 4, '2026-08-01T00:00:00Z');
        """
    )
    conn.commit()
    conn.close()

    store = SqliteStore(path)
    assert store.revision() == 4
    n = store.guardar_segunda_opinion(
        [
            {
                "fecha": "2026-08-01",
                "game_id": "g1",
                "visitante": "A",
                "home": "B",
                "pick": "B ML",
                "verdict": "agree",
                "confidence": 0.4,
                "reason": "se sostiene",
                "model": "nvidia/nemotron-3.5-bolt-e4b",
                "creado_en": "2026-08-01T18:00:00Z",
            }
        ]
    )
    assert n == 1
    assert store.guardar_segunda_opinion(
        [
            {
                "fecha": "2026-08-01",
                "game_id": "g1",
                "pick": "OTRO",
                "verdict": "disagree",
                "confidence": 0.9,
                "reason": "tarde",
                "model": "otro",
                "creado_en": "2026-08-01T19:00:00Z",
            }
        ]
    ) == 0
    assert store.revision() == 4
    assert store.cargar()["capital"] == 100
    filas = store.listar_segunda_opinion()
    assert len(filas) == 1
    assert filas[0]["verdict"] == "agree"
    assert filas[0]["pick"] == "B ML"


def test_comparacion_agree_contra_disagree():
    memoria = {
        "dias": [
            {
                "fecha": "2026-08-01",
                "predicciones": [
                    {
                        "game_id": "a",
                        "pick": "A",
                        "estado": "liquidado",
                        "resultado": "acierto",
                        "profit": 8,
                        "stake_virtual": 10,
                        "odds": 1.8,
                    },
                    {
                        "game_id": "b",
                        "pick": "B",
                        "estado": "liquidado",
                        "resultado": "fallo",
                        "profit": -10,
                        "stake_virtual": 10,
                        "odds": 1.9,
                    },
                    {
                        "game_id": "c",
                        "pick": "C",
                        "estado": "liquidado",
                        "resultado": "acierto",
                        "profit": 9,
                        "stake_virtual": 5,
                        "odds": 2.8,
                    },
                    {
                        "game_id": "d",
                        "pick": "D",
                        "estado": "pendiente",
                        "resultado": None,
                        "stake_virtual": 5,
                        "odds": 1.7,
                    },
                ],
            }
        ]
    }
    filas = [
        {"fecha": "2026-08-01", "game_id": "a", "verdict": "agree", "pick": "A"},
        {"fecha": "2026-08-01", "game_id": "b", "verdict": "agree", "pick": "B"},
        {"fecha": "2026-08-01", "game_id": "c", "verdict": "disagree", "pick": "C"},
        {"fecha": "2026-08-01", "game_id": "d", "verdict": "unsure", "pick": "D"},
        {"fecha": "2026-08-01", "game_id": "huerfano", "verdict": "disagree", "pick": "Z"},
    ]
    out = so.comparar(memoria, filas)
    assert out["agree"]["n"] == 2
    assert out["agree"]["record"] == "1-1"
    assert out["agree"]["win_rate"] == 50.0
    assert out["agree"]["profit"] == -2
    assert out["agree"]["roi_pct"] == -10.0
    assert out["disagree"]["n"] == 1
    assert out["disagree"]["win_rate"] == 100.0
    assert out["disagree"]["profit"] == 9
    assert out["disagree"]["roi_pct"] == 180.0
    assert out["unsure"]["n"] == 0
    assert out["pendientes"] == 1
    assert out["sin_pick"] == 1
    assert out["liquidadas"] == 3


def test_registrar_un_lote_y_no_repite_ni_cambia_el_pick(monkeypatch):
    ahora = datetime.now(TZ)
    mem = {"dias": [], "stake_por_juego": 3, "dia_actual": 1, "experimento_activo": True, "capital": 100}
    juegos = [
        _juego("cerca", 40, ahora, odds=1.91),
        _juego("temprano", 75, ahora, odds=2.1),
        _juego("lejos", 180, ahora),
    ]
    _aislar_registro(monkeypatch, mem, juegos)
    monkeypatch.setenv("NVIDIA_API_KEY", "k-test")
    llamadas = []

    def _post(url, headers=None, json=None, timeout=None):
        llamadas.append(json)
        cuerpo = json["messages"][1]["content"]
        assert "cerca" in cuerpo and "temprano" in cuerpo
        assert "lejos" not in cuerpo
        return _chat(
            '{"reviews":['
            '{"game_id":"cerca","verdict":"disagree","confidence":0.66,"reason":"la cuota ya se movió"},'
            '{"game_id":"temprano","verdict":"agree","confidence":0.55,"reason":"el abridor se sostiene"}'
            ']}'
        )

    monkeypatch.setattr(so.requests, "post", _post)
    out = srv.registrar_predicciones_del_dia(forzar=False)
    assert out["predicciones_nuevas"] == 2
    assert len(llamadas) == 1
    preds = {p["game_id"]: p for p in mem["dias"][0]["predicciones"]}
    assert preds["cerca"]["pick"] == "Home ML"
    assert preds["cerca"]["odds"] == 1.91
    assert preds["cerca"]["edge"] == 4.5
    assert preds["cerca"]["stake_virtual"] == 3.0
    assert "segunda_opinion" not in preds["cerca"]
    assert preds["temprano"]["odds"] == 2.1

    juegos[0]["pick"] = "Away ML"
    juegos[0]["odds"] = 3.4
    juegos[0]["edge"] = 99
    out2 = srv.registrar_predicciones_del_dia(forzar=True)
    assert out2["predicciones_nuevas"] == 0
    assert len(llamadas) == 1
    otra = next(p for p in mem["dias"][0]["predicciones"] if p["game_id"] == "cerca")
    assert otra["pick"] == "Home ML"
    assert otra["odds"] == 1.91
    assert otra["edge"] == 4.5

    filas = {f["game_id"]: f for f in SqliteStore(srv.DATA_DIR / "memoria.sqlite").listar_segunda_opinion()}
    assert filas["cerca"]["verdict"] == "disagree"
    assert filas["temprano"]["verdict"] == "agree"
    assert otra["pick"] == "Home ML"


def test_bloqueo_revisa_despues_del_candado_sin_cambiar_el_resultado(monkeypatch):
    orden = []

    def locked(*_a, **_k):
        orden.append("lock")
        return {"ok": True, "pick": "Home ML", "stake": 3, "edge": 4.5, "odds": 1.91}

    def revisar(*_a, **_k):
        orden.append("revision")
        return None

    monkeypatch.setattr(srv, "_bloquear_juego_locked", locked)
    monkeypatch.setattr(srv, "_permite_bloqueo_dinero", lambda *_a, **_k: (True, ""))
    monkeypatch.setattr(
        srv,
        "obtener_juegos_fecha",
        lambda *_a, **_k: [{"id": "g", "estado": "PROGRAMADO", "pick": "Home ML"}],
    )
    monkeypatch.setattr(srv, "_revisar_segunda_opinion", revisar)
    monkeypatch.setattr(srv, "cargar_config", lambda: dict(CFG))
    out = srv.bloquear_juego("g")
    assert out == {"ok": True, "pick": "Home ML", "stake": 3, "edge": 4.5, "odds": 1.91}
    assert orden == ["lock", "revision"]


def test_endpoint_publico_no_escribe_ni_llama(monkeypatch):
    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)
    monkeypatch.delenv("CRON_SECRET", raising=False)

    def _prohibido(*_a, **_k):
        raise AssertionError("el GET no llama a NVIDIA")

    monkeypatch.setattr(so.requests, "post", _prohibido)

    memoria = {
        "capital": 100,
        "capital_inicial": 100,
        "dia_actual": 1,
        "stake_por_juego": 3,
        "dias": [
            {
                "fecha": "2026-08-04",
                "dia": 1,
                "predicciones": [
                    {
                        "game_id": "a",
                        "pick": "BOS ML",
                        "estado": "liquidado",
                        "resultado": "acierto",
                        "profit": 4,
                        "stake_virtual": 5,
                        "odds": 1.8,
                    }
                ],
                "apuestas": [],
            }
        ],
    }
    srv.guardar_memoria(memoria)
    SqliteStore(srv.DATA_DIR / "memoria.sqlite").guardar_segunda_opinion(
        [
            {
                "fecha": "2026-08-04",
                "game_id": "a",
                "visitante": "NYY",
                "home": "BOS",
                "pick": "BOS ML",
                "verdict": "agree",
                "confidence": 0.7,
                "reason": "sin lesión nueva",
                "model": so.DEFAULT_MODEL,
                "creado_en": "2026-08-04T17:00:00Z",
            }
        ]
    )
    antes = srv.cargar_memoria()
    foto = copy.deepcopy(antes)

    def _no_guardar(*_a, **_k):
        raise AssertionError("el endpoint no debe guardar memoria")

    monkeypatch.setattr(srv, "guardar_memoria", _no_guardar)
    monkeypatch.setattr(srv.app.router, "lifespan_context", _sin_motor)
    with TestClient(srv.app) as client:
        response = client.get("/api/segunda-opinion")
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["modo"] == "sombra"
    assert body["afecta_picks"] is False
    assert body["clave_configurada"] is False
    assert body["comparacion"]["agree"]["n"] == 1
    assert body["comparacion"]["agree"]["win_rate"] == 100.0
    assert body["comparacion"]["agree"]["roi_pct"] == 80.0
    assert body["veredictos"][0]["resultado"] == "acierto"
    assert body["veredictos"][0]["reason"] == "sin lesión nueva"
    assert srv.cargar_memoria()["dias"] == foto["dias"]

    health = srv.api_health()
    assert health["ok"] is True
    assert health["servicio"] == "quantum-mlb"


def test_panel_muestra_la_comparacion_en_solo_lectura():
    html = Path("QuantumMLB.html").read_text(encoding="utf-8")
    assert 'id="segunda-opinion"' in html
    assert "/api/segunda-opinion" in html
    assert "Modo sombra: el veredicto solo se registra" in html
    assert "No bloquea, no cambia el pick, el stake ni el orden." in html
    assert "function pintarSegundaOpinion" in html


@asynccontextmanager
async def _sin_motor(_app):
    yield
