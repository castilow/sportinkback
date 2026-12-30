"""Sincronización RFFM con muchos equipos (Postgres TEMPORAL local; la RFFM se simula).

    RFFM_TEST_DATABASE_URL=postgresql://postgres@localhost:5434/postgres pytest tests/test_rffm_sync.py
"""
import asyncio
import os
import sys
import time
import uuid
from pathlib import Path
from unittest.mock import patch

import pytest

DSN = os.environ.get("RFFM_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DSN, reason="Requiere Postgres temporal: RFFM_TEST_DATABASE_URL")
BACKEND = str(Path(__file__).resolve().parents[1])
sys.path.insert(0, BACKEND)

N = 25


def _fake_next(url):
    time.sleep(0.2)
    if "competicion=1007" in url:
        from fastapi import HTTPException
        raise HTTPException(status_code=502, detail="No se pudo contactar RFFM: timeout")
    if "calendario" in url:
        return {"props": {"pageProps": {"calendar": {"rounds": [
            {"jornada": j, "equipos": [{"equipo_local": "C.F. RAYO MAJADAHONDA 'A'", "equipo_visitante": f"RIVAL {j}"}]} for j in range(1, 31)]}}}}
    if "goleadores" in url:
        return {"props": {"pageProps": {"scorers": {"goles": [{"jugador": f"J{i}", "equipo": "C.F. RAYO MAJADAHONDA", "goles": i} for i in range(15)]}}}}
    return {"props": {"pageProps": {"standings": {"clasificacion": [{"posicion": i, "nombre": f"EQ {i}"} for i in range(1, 17)]}}}}


@pytest.fixture
def srv(monkeypatch):
    from psycopg.conninfo import conninfo_to_dict
    if conninfo_to_dict(DSN).get("host", "") not in ("localhost", "127.0.0.1", "::1"):
        pytest.fail("Solo Postgres local temporal")
    import postgres_compat
    with patch.dict(os.environ, {"DATABASE_URL": DSN, "SKIP_SEED": "1", "SUPABASE_JWT_SECRET": "x" * 40}):
        import server
    monkeypatch.setattr(server, "db", postgres_compat.PostgresCompatDB(DSN))
    club = str(uuid.uuid4())
    yield server, club
    import psycopg
    with psycopg.connect(DSN) as c:
        c.execute("delete from public.app_documents where doc->>'club_id' = %s", (club,))


def test_insert_many_en_bloque(srv):
    server, club = srv
    docs = [{"id": str(uuid.uuid4()), "club_id": club, "n": i, "txt": "O'Donnell «ñ» 50%"} for i in range(450)]
    res = asyncio.run(server.db.rffm_test_docs.insert_many(docs))
    assert len(res) == 450 and all(r.inserted_id for r in res)
    back = asyncio.run(server.db.rffm_test_docs.find({"club_id": club}).to_list(1000))
    assert len(back) == 450 and back[0]["txt"] == "O'Donnell «ñ» 50%"


def test_sincronizar_todos_en_segundo_plano(srv):
    server, club = srv
    from httpx import ASGITransport, AsyncClient
    import deps
    user = {"id": "u1", "role": "coordinator", "club_id": club, "name": "Adri"}
    server.app.dependency_overrides[deps.get_current_user] = lambda: user

    async def go():
        for i in range(N):
            u = f"https://www.rffm.es/competicion/calendario?temporada=22&competicion={1000 + i}&grupo={i}&tipojuego=1"
            await server.db.rffm_teams.insert_one({"id": str(uuid.uuid4()), "club_id": club, "team_name": f"E{i:02d}", "calendar_url": u})
        async with AsyncClient(transport=ASGITransport(app=server.app), base_url="http://t") as c:
            t0 = time.time()
            r = await c.post("/api/rffm/sync-all")
            assert r.status_code == 200 and r.json()["running"] and r.json()["total"] == N
            assert time.time() - t0 < 2                         # responde al momento
            assert (await c.post("/api/rffm/sync-all")).json()["total"] == N  # no lanza otra a la vez
            t1 = time.time()
            assert (await c.get("/api/rffm/teams")).status_code == 200
            assert time.time() - t1 < 2                         # la app no se congela
            while (st := (await c.get("/api/rffm/sync-status")).json())["running"]:
                await asyncio.sleep(0.2)
            assert st["done"] == N and st["ok"] == N - 1 and st["failed"] == 1
            assert [x["team"] for x in st["results"] if not x["ok"]] == ["E07"]
            assert len((await c.get("/api/rffm/matches")).json()) == (N - 1) * 30
            assert len((await c.get("/api/rffm/scorers")).json()) == (N - 1) * 15   # antes cortaba en 500
            await c.post("/api/rffm/sync-all")
            while (await c.get("/api/rffm/sync-status")).json()["running"]:
                await asyncio.sleep(0.2)
            assert len((await c.get("/api/rffm/matches")).json()) == (N - 1) * 30   # sin duplicados
            teams = (await c.get("/api/rffm/teams")).json()["teams"]
            assert "timeout" in next(t for t in teams if t["team_name"] == "E07")["last_error"]
    try:
        with patch.object(server, "_fetch_next_data", _fake_next):
            asyncio.run(go())
    finally:
        server.app.dependency_overrides.clear()
