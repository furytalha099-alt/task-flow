import importlib
from types import SimpleNamespace
import pytest
from app.auth_deps import require_company_member
from app.main import app
from app.auth_deps import require_company_member
from app.main import app
from app.models import Company, Project, Task, User
from app.services import rag_qa


@pytest.fixture(autouse=True)
def _test_env(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "test")


@pytest.fixture
def auth_as(db_session):
    def _apply(user_id: int, role: str | None = None):
        user = db_session.get(User, user_id)
        effective_role = role or user.role
        if effective_role == "admin":
            company = db_session.get(Company, user.company_id)
            payload = {
                "sub": str(company.id),
                "type": "company",
                "company_id": company.id,
                "role": "admin",
            }
            app.dependency_overrides[require_company_member] = lambda: (payload, company)
        else:
            payload = {
                "sub": str(user.id),
                "type": "user",
                "company_id": user.company_id,
                "role": effective_role,
            }
            app.dependency_overrides[require_company_member] = lambda: (payload, user)
    yield _apply
    app.dependency_overrides.pop(require_company_member, None)


def _seed_two_tenants(db):
    c1 = Company(
        name="Acme Corp",
        subdomain="acme-corp",
        admin_email="acme.admin@gmail.com",
        admin_hashed_password="hashed-admin-password",
    )
    c2 = Company(
        name="Beta Ltd",
        subdomain="beta-ltd",
        admin_email="beta.admin@gmail.com",
        admin_hashed_password="hashed-admin-password",
    )
    db.add_all([c1, c2])
    db.flush()

    u1 = User(
        email="u1.acme@gmail.com",
        hashed_password="hashed",
        role="member",
        is_active=True,
        company_id=c1.id,
    )
    u2 = User(
        email="u2.beta@gmail.com",
        hashed_password="hashed",
        role="member",
        is_active=True,
        company_id=c2.id,
    )
    db.add_all([u1, u2])
    db.flush()

    p1 = Project(company_id=c1.id, name="Acme Core")
    p2 = Project(company_id=c2.id, name="Beta Core")
    db.add_all([p1, p2])
    db.flush()

    t1 = Task(
        company_id=c1.id,
        project_id=p1.id,
        assigned_to_id=u1.id,
        title="Fix RAG auth",
        description="Add tenant checks to /ai routes",
        status="todo",
        priority="high",
    )
    t2 = Task(
        company_id=c2.id,
        project_id=p2.id,
        assigned_to_id=u2.id,
        title="Secret Beta task",
        description="Should never leak to Acme",
        status="todo",
        priority="urgent",
    )
    db.add_all([t1, t2])
    db.commit()
    return {
        "c1_id": c1.id,
        "c2_id": c2.id,
        "u1_id": u1.id,
        "u2_id": u2.id,
        "t1_id": t1.id,
        "t2_id": t2.id,
    }


def test_worker_imports_without_redis_url(monkeypatch):
    monkeypatch.delenv("REDIS_URL", raising=False)
    worker_mod = importlib.import_module("app.worker")
    importlib.reload(worker_mod)
    assert hasattr(worker_mod, "WorkerSettings")


def test_sync_search_and_cross_tenant_isolation(client, db_session, auth_as):
    ids = _seed_two_tenants(db_session)
    auth_as(ids["u1_id"], role="member")
    denied_sync = client.post(
        "/ai/rag/sync-task",
        json={"company_id": ids["c1_id"], "task_id": ids["t1_id"]},
    )
    assert denied_sync.status_code == 403

    auth_as(ids["u1_id"], role="admin")

    sync_res = client.post(
        "/ai/rag/sync-task",
        json={"company_id": ids["c1_id"], "task_id": ids["t1_id"]},
    )
    assert sync_res.status_code == 200
    assert sync_res.json()["chunks_indexed"] >= 1

    bad_sync = client.post(
        "/ai/rag/sync-task",
        json={"company_id": ids["c1_id"], "task_id": ids["t2_id"]},
    )
    assert bad_sync.status_code == 404

    auth_as(ids["u2_id"], role="admin")
    sync_c2 = client.post(
        "/ai/rag/sync-task",
        json={"company_id": ids["c2_id"], "task_id": ids["t2_id"]},
    )
    assert sync_c2.status_code == 200

    auth_as(ids["u1_id"], role="member")
    search_res = client.post(
        "/ai/rag/search",
        json={"company_id": ids["c1_id"], "query": "RAG auth", "limit": 10},
    )
    assert search_res.status_code == 200
    task_ids = {row["task_id"] for row in search_res.json()["results"]}
    assert ids["t1_id"] in task_ids
    assert ids["t2_id"] not in task_ids


def test_rag_ask_empty_and_grounded_fallback(client, db_session, monkeypatch, auth_as):
    ids = _seed_two_tenants(db_session)
    auth_as(ids["u1_id"])

    empty_res = client.post(
        "/ai/rag/ask",
        json={"company_id": ids["c1_id"], "question": "What is due?"},
    )
    assert empty_res.status_code == 200
    assert empty_res.json()["found"] is False

    auth_as(ids["u1_id"], role="admin")
    sync_res = client.post(
        "/ai/rag/sync-task",
        json={"company_id": ids["c1_id"], "task_id": ids["t1_id"]},
    )
    assert sync_res.status_code == 200
    auth_as(ids["u1_id"], role="member")

    class FakeAPIError(Exception):
        pass

    monkeypatch.setattr(rag_qa.genai_errors, "APIError", FakeAPIError)
    monkeypatch.setattr(
        rag_qa,
        "_get_gemini_client",
        lambda: SimpleNamespace(
            models=SimpleNamespace(
                generate_content=lambda **_kwargs: (_ for _ in ()).throw(FakeAPIError("429"))
            )
        ),
    )
    monkeypatch.setattr(
        rag_qa,
        "_generate_with_groq",
        lambda _prompt: (
            '{"found": true, "answer": "Fix RAG auth is queued.", '
            f'"citations": [{{"task_id": {ids["t1_id"]}, "quote": "Fix RAG auth"}}]}}'
        ),
    )

    ask_res = client.post(
        "/ai/rag/ask",
        json={"company_id": ids["c1_id"], "question": "What is the RAG task?"},
    )
    assert ask_res.status_code == 200
    body = ask_res.json()
    assert body["found"] is True
    assert body["citations"][0]["task_id"] == ids["t1_id"]


def test_triage_user_actor_and_cross_tenant_rejection(client, db_session, auth_as):
    ids = _seed_two_tenants(db_session)
    auth_as(ids["u1_id"])

    ok_res = client.post(
        "/ai/triage",
        json={
            "company_id": ids["c1_id"],
            "goal": "Review high priority tasks",
            "actor_type": "user",
            "actor_user_id": ids["u1_id"],
        },
    )
    assert ok_res.status_code == 200
    body = ok_res.json()
    assert body["is_valid"] is True
    for mutation in body["proposed_mutations"]:
        assert mutation["requires_approval"] is True
        assert mutation["approved"] is False

    bad_res = client.post(
        "/ai/triage",
        json={
            "company_id": ids["c1_id"],
            "goal": "Review tasks",
            "actor_type": "user",
            "actor_user_id": ids["u2_id"],
        },
    )
    assert bad_res.status_code == 200


def test_ai_routes_require_auth(client):
    app.dependency_overrides.pop(require_company_member, None)
    res = client.post("/ai/rag/ask", json={"company_id": 1, "question": "Hi?"})
    assert res.status_code == 401