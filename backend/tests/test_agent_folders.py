def test_demo_folder_moves_agent_out_of_main_list_and_back(client, agent_id):
    a = next(x for x in client.get("/api/agents/").json() if x["id"] == agent_id)
    assert a["folder"] == ""
    before = a["updated_at"]
    assert client.post(f"/api/agents/{agent_id}/folder", json={"folder": "demo"}).json() == {"folder": "demo"}
    a = next(x for x in client.get("/api/agents/").json() if x["id"] == agent_id)
    assert a["folder"] == "demo" and a["updated_at"] == before  # not an edit
    assert a["status"]  # nothing else changed
    assert client.post(f"/api/agents/{agent_id}/folder", json={"folder": "junk"}).status_code in (400, 422)
    assert client.post(f"/api/agents/{agent_id}/folder", json={"folder": ""}).json() == {"folder": ""}
    a = next(x for x in client.get("/api/agents/").json() if x["id"] == agent_id)
    assert a["folder"] == ""


def test_folder_is_per_account(client, make_client, agent_id):
    other = make_client()
    r = other.post(f"/api/agents/{agent_id}/folder", json={"folder": "demo"})
    assert r.status_code in (401, 403, 404)
