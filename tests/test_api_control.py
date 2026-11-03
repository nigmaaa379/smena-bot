"""Центр контроля: API для администратора и статика веб-админки /admin."""
import pytest

from tests.conftest import NOW
from tests.factories import make_employer, make_worker

ADMIN, EMPLOYER, WORKER = 999, 200, 100


async def break_balance(services):
    """Баланс без истории операций — гарантированная критичная находка balance_mismatch."""
    await services.db.execute("INSERT INTO balances (user_id, available, updated_at) VALUES (?, 100, ?)",
                              (EMPLOYER, NOW.isoformat()))


@pytest.fixture
async def world(api):
    services = api.context.services
    await make_employer(services, user_id=EMPLOYER)
    await make_worker(services, user_id=WORKER)
    tokens = {uid: await api.login(uid) for uid in (ADMIN, WORKER)}
    return api, services, tokens


async def test_control_requires_admin(world):
    api, _, tokens = world
    for method, path in (("GET", "/api/v1/admin/control"), ("GET", "/api/v1/admin/control/findings"),
                         ("POST", "/api/v1/admin/control/run"), ("POST", "/api/v1/admin/control/findings/1/resolve")):
        status, body, _ = await api.request(method, path, token=tokens[WORKER])
        assert status == 403 and body["error"]["code"] == "forbidden", path
        status, _, _ = await api.request(method, path)
        assert status == 401, path


async def test_overview_run_and_findings(world):
    api, services, tokens = world
    status, body, _ = await api.get("/api/v1/admin/control", token=tokens[ADMIN])
    assert status == 200
    data = body["data"]
    assert data["last_run"] is None and data["summary"]["open"] == 0
    assert {k["key"] for k in data["kpi"]} >= {"fill_rate", "no_show_rate", "gmv", "leak_rate"}
    assert len(data["rules"]) == len(services.control.checks) and "money" in data["categories"]
    assert data["limits"]["pair_month_hours"] > 0

    await break_balance(services)
    status, body, _ = await api.post("/api/v1/admin/control/run", token=tokens[ADMIN])
    assert status == 200 and body["data"]["report"]["new"] >= 1 and body["data"]["report"]["failed"] == []
    assert body["data"]["summary"]["by_severity"]["critical"] >= 1

    status, body, _ = await api.get("/api/v1/admin/control/findings?severity=critical&category=money",
                                    token=tokens[ADMIN])
    assert status == 200 and body["meta"]["total"] == 1
    [finding] = body["data"]
    assert finding["code"] == "balance_mismatch" and finding["users"][0]["id"] == EMPLOYER
    _, body, _ = await api.get("/api/v1/admin/control", token=tokens[ADMIN])
    assert body["data"]["last_run"]["new"] >= 1


async def test_finding_actions(world):
    api, services, tokens = world
    await break_balance(services)
    await services.control.run()
    [finding] = (await services.control.list_findings(code="balance_mismatch"))[0]
    url = f"/api/v1/admin/control/findings/{finding['id']}"
    status, body, _ = await api.post(f"{url}/ignore", {"note": "тестовые данные"}, token=tokens[ADMIN])
    assert status == 200 and body["data"]["status"] == "ignored" and body["data"]["note"] == "тестовые данные"
    status, body, _ = await api.post(f"{url}/ignore", {}, token=tokens[ADMIN])
    assert status == 409
    status, body, _ = await api.post(f"{url}/reopen", token=tokens[ADMIN])
    assert status == 200 and body["data"]["status"] == "open"
    status, body, _ = await api.post(f"{url}/resolve", {"note": "поправили"}, token=tokens[ADMIN])
    assert status == 200 and body["data"]["status"] == "resolved" and body["data"]["resolved_by"] == ADMIN
    _, body, _ = await api.get("/api/v1/admin/control/findings?status=resolved", token=tokens[ADMIN])
    assert [f["id"] for f in body["data"]] == [finding["id"]]
    assert (await api.post(f"{url}/delete", token=tokens[ADMIN]))[0] == 404
    assert (await api.post("/api/v1/admin/control/findings/424242/resolve", token=tokens[ADMIN]))[0] == 404


async def test_invalid_query(world):
    api, _, tokens = world
    for query in ("status=done", "severity=low", "category=x", "limit=0", "limit=9999"):
        status, body, _ = await api.get(f"/api/v1/admin/control/findings?{query}", token=tokens[ADMIN])
        assert status == 400, query


async def test_admin_web_page(api):
    status, body, headers = await api.get("/admin")
    assert status == 200 and headers["Content-Type"].startswith("text/html")
    assert "Центр контроля" in body and "/admin/app.js" in body and "<script>" not in body
    csp = headers["Content-Security-Policy"]
    assert "script-src 'self'" in csp and "connect-src 'self'" in csp and "frame-ancestors 'none'" in csp
    assert headers["X-Frame-Options"] == "DENY" and headers["Cache-Control"] == "no-store"
    status, body, headers = await api.get("/admin/app.js")
    assert status == 200 and headers["Content-Type"].startswith("application/javascript")
    assert "innerHTML" not in body and "/api/v1" in body
    status, _, headers = await api.get("/admin/app.css")
    assert status == 200 and headers["Content-Type"].startswith("text/css")
    for path in ("/admin/../config.py", "/admin/secret.txt", "/admin/index.html"):
        status, _, _ = await api.get(path)
        assert status == 404, path
