"""Project membership endpoints and global role changes, end to end.

World (see conftest): admin; alice manages project P; bob is a manager with no
access to P; carol and dave are members of P; erin belongs to no project.

Covers who may list, add, promote and remove members, the error for every
rejected case, and that each change is committed (read back through the API).
"""

from __future__ import annotations

import uuid

import pytest
from httpx import AsyncClient

from tests.auth.conftest import Actor, World

pytestmark = pytest.mark.asyncio


def _code(response) -> str:
    return response.json()["detail"]["error"]["code"]


async def _members(client: AsyncClient, world: World) -> dict[str, str]:
    """user_id -> project role, as the admin sees it."""
    res = await client.get(
        f"/projects/{world.project_id}/members", headers=world.admin.headers
    )
    assert res.status_code == 200, res.text
    return {m["user_id"]: m["role"] for m in res.json()}


async def _add(client: AsyncClient, world: World, user: Actor, actor: Actor):
    return await client.post(
        f"/projects/{world.project_id}/members",
        json={"user_id": user.id},
        headers=actor.headers,
    )


# ---------------------------------------------------------------------------
# GET /projects/{id}/members
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("who", ["admin", "alice", "carol"])
async def test_project_people_and_admins_can_list_members(
    client: AsyncClient, world: World, who: str
):
    res = await client.get(
        f"/projects/{world.project_id}/members",
        headers=getattr(world, who).headers,
    )

    assert res.status_code == 200
    roles = {m["user_id"]: m["role"] for m in res.json()}
    assert roles == {
        world.alice.id: "manager",
        world.carol.id: "member",
        world.dave.id: "member",
    }
    # no password or hash in the response
    assert set(res.json()[0]) == {"user_id", "name", "username", "email", "role"}


@pytest.mark.parametrize("who", ["bob", "erin"])
async def test_outsiders_cannot_see_that_the_project_exists(
    client: AsyncClient, world: World, who: str
):
    res = await client.get(
        f"/projects/{world.project_id}/members",
        headers=getattr(world, who).headers,
    )

    # 404, not 403: an outsider learns nothing about the project
    assert res.status_code == 404
    assert _code(res) == "PROJECT_NOT_FOUND"


# ---------------------------------------------------------------------------
# POST /projects/{id}/members
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("who", ["alice", "admin"])
async def test_manager_or_admin_adds_a_member(
    client: AsyncClient, world: World, who: str
):
    res = await _add(client, world, world.erin, getattr(world, who))

    assert res.status_code == 201
    assert res.json()["user_id"] == world.erin.id
    assert res.json()["role"] == "member"
    assert (await _members(client, world))[world.erin.id] == "member"


async def test_a_member_cannot_add_members(client: AsyncClient, world: World):
    res = await _add(client, world, world.erin, world.carol)

    assert res.status_code == 403
    assert _code(res) == "FORBIDDEN"
    assert world.erin.id not in await _members(client, world)


async def test_adding_an_existing_member_is_a_conflict(
    client: AsyncClient, world: World
):
    res = await _add(client, world, world.carol, world.alice)

    assert res.status_code == 409
    assert _code(res) == "ALREADY_PROJECT_MEMBER"


async def test_adding_an_unknown_user_is_not_found(client: AsyncClient, world: World):
    res = await client.post(
        f"/projects/{world.project_id}/members",
        json={"user_id": str(uuid.uuid4())},
        headers=world.alice.headers,
    )

    assert res.status_code == 404
    assert _code(res) == "USER_NOT_FOUND"


async def test_adding_to_an_unknown_project_is_not_found(
    client: AsyncClient, world: World
):
    res = await client.post(
        f"/projects/{uuid.uuid4()}/members",
        json={"user_id": world.erin.id},
        headers=world.admin.headers,
    )

    assert res.status_code == 404
    assert _code(res) == "PROJECT_NOT_FOUND"


# ---------------------------------------------------------------------------
# POST /projects/{id}/managers (admin only)
# ---------------------------------------------------------------------------


async def test_admin_makes_a_manager_role_user_a_project_manager(
    client: AsyncClient, world: World
):
    res = await client.post(
        f"/projects/{world.project_id}/managers",
        json={"user_id": world.bob.id},
        headers=world.admin.headers,
    )

    assert res.status_code == 200
    assert res.json()["role"] == "manager"
    assert (await _members(client, world))[world.bob.id] == "manager"
    # and bob can now manage the project
    assert (await _add(client, world, world.erin, world.bob)).status_code == 201


async def test_assigning_a_manager_twice_is_a_no_op(client: AsyncClient, world: World):
    for _ in range(2):
        res = await client.post(
            f"/projects/{world.project_id}/managers",
            json={"user_id": world.alice.id},
            headers=world.admin.headers,
        )
        assert res.status_code == 200
        assert res.json()["role"] == "manager"
    assert list((await _members(client, world)).values()).count("manager") == 1


async def test_only_manager_role_users_can_manage_projects(
    client: AsyncClient, world: World
):
    res = await client.post(
        f"/projects/{world.project_id}/managers",
        json={"user_id": world.carol.id},
        headers=world.admin.headers,
    )

    assert res.status_code == 422
    assert _code(res) == "INVALID_ROLE_ASSIGNMENT"
    assert (await _members(client, world))[world.carol.id] == "member"


@pytest.mark.parametrize("who", ["alice", "carol"])
async def test_only_admins_assign_managers(client: AsyncClient, world: World, who):
    res = await client.post(
        f"/projects/{world.project_id}/managers",
        json={"user_id": world.bob.id},
        headers=getattr(world, who).headers,
    )

    assert res.status_code == 403
    assert world.bob.id not in await _members(client, world)


# ---------------------------------------------------------------------------
# DELETE /projects/{id}/members/{user_id}
# ---------------------------------------------------------------------------


async def test_manager_removes_a_member(client: AsyncClient, world: World):
    res = await client.delete(
        f"/projects/{world.project_id}/members/{world.dave.id}",
        headers=world.alice.headers,
    )

    assert res.status_code == 204
    assert world.dave.id not in await _members(client, world)


async def test_a_member_cannot_remove_anyone(client: AsyncClient, world: World):
    res = await client.delete(
        f"/projects/{world.project_id}/members/{world.dave.id}",
        headers=world.carol.headers,
    )

    assert res.status_code == 403
    assert world.dave.id in await _members(client, world)


async def test_only_an_admin_can_remove_a_manager(client: AsyncClient, world: World):
    await client.post(
        f"/projects/{world.project_id}/managers",
        json={"user_id": world.bob.id},
        headers=world.admin.headers,
    )

    by_manager = await client.delete(
        f"/projects/{world.project_id}/members/{world.bob.id}",
        headers=world.alice.headers,
    )
    assert by_manager.status_code == 403
    assert _code(by_manager) == "FORBIDDEN"

    by_admin = await client.delete(
        f"/projects/{world.project_id}/members/{world.bob.id}",
        headers=world.admin.headers,
    )
    assert by_admin.status_code == 204
    assert world.bob.id not in await _members(client, world)


async def test_removing_a_non_member_is_not_found(client: AsyncClient, world: World):
    res = await client.delete(
        f"/projects/{world.project_id}/members/{world.erin.id}",
        headers=world.alice.headers,
    )

    assert res.status_code == 404
    assert _code(res) == "PROJECT_MEMBER_NOT_FOUND"


# ---------------------------------------------------------------------------
# PATCH /users/{id}/role
# ---------------------------------------------------------------------------


async def test_demoting_a_manager_also_demotes_their_project_roles(
    client: AsyncClient, world: World
):
    res = await client.patch(
        f"/users/{world.alice.id}/role",
        json={"role": "member"},
        headers=world.admin.headers,
    )

    assert res.status_code == 200
    assert res.json()["role"] == "member"
    # one transaction: the global role and the project role changed together
    assert (await _members(client, world))[world.alice.id] == "member"
    assert (await _add(client, world, world.erin, world.alice)).status_code == 403


async def test_admins_cannot_change_their_own_role(client: AsyncClient, world: World):
    res = await client.patch(
        f"/users/{world.admin.id}/role",
        json={"role": "member"},
        headers=world.admin.headers,
    )

    assert res.status_code == 409
    assert _code(res) == "CANNOT_CHANGE_OWN_ROLE"


async def test_only_admins_change_roles(client: AsyncClient, world: World):
    res = await client.patch(
        f"/users/{world.erin.id}/role",
        json={"role": "manager"},
        headers=world.alice.headers,
    )

    assert res.status_code == 403
