import pytest
from httpx import AsyncClient


def _steps(body):
    return {s["id"]: s["done"] for s in body["steps"]}


@pytest.mark.asyncio
async def test_onboarding_requires_login(client: AsyncClient):
    res = await client.get("/api/v1/onboarding/status")
    assert res.status_code == 401


@pytest.mark.asyncio
async def test_onboarding_tracks_progress(client: AsyncClient, admin_headers):
    res = await client.get("/api/v1/onboarding/status", headers=admin_headers)
    assert res.status_code == 200
    body = res.json()
    assert body["total"] == 6
    steps = _steps(body)
    # The fixture user already has a name and title, nothing else.
    assert steps == {
        "resume": False, "profile": True, "preferences": False,
        "find_jobs": False, "prepare": False, "apply": False,
    }
    assert body["next_step"] == "resume"
    assert body["is_complete"] is False

    # Choosing target roles completes the preferences step.
    res = await client.put(
        "/api/v1/profile", json={"target_roles": ["AI Engineer"]}, headers=admin_headers
    )
    assert res.status_code == 200
    steps = _steps((await client.get("/api/v1/onboarding/status", headers=admin_headers)).json())
    assert steps["preferences"] is True

    # Preparing and approving an application completes the last two steps.
    job = await client.post(
        "/api/v1/jobs/manual",
        json={
            "title": "AI Engineer", "company": "Acme", "location": "Remote",
            "description": "Python and FastAPI work.", "skills_required": ["Python"],
        },
        headers=admin_headers,
    )
    assert job.status_code == 201
    prep = await client.post(f"/api/v1/applications/prepare/{job.json()['id']}", headers=admin_headers)
    assert prep.status_code == 200
    body = (await client.get("/api/v1/onboarding/status", headers=admin_headers)).json()
    assert _steps(body)["prepare"] is True
    assert _steps(body)["apply"] is False

    approve = await client.post(f"/api/v1/applications/{prep.json()['id']}/approve", headers=admin_headers)
    assert approve.status_code == 200
    body = (await client.get("/api/v1/onboarding/status", headers=admin_headers)).json()
    assert _steps(body)["apply"] is True
    assert body["next_step"] == "resume"
