from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import app


@pytest.fixture()
def client():
    with TestClient(app) as c:
        yield c


SHARED = {
    "mask": ["#.#", "#.#", "#.#"],
    "slots": [{"slot_id": "S", "cells": [[0, 0], [0, 2]], "displacement": 1}],
}


def test_health(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_root_redirects_to_docs(client):
    response = client.get("/", follow_redirects=False)
    assert response.status_code in (302, 307)
    assert response.headers["location"] == "/docs"


def test_openapi_documents_everything(client):
    schema = client.get("/openapi.json").json()
    assert schema["info"]["title"]
    assert "/precheck" in schema["paths"]
    assert "/registrations" in schema["paths"]


def test_precheck_reports_shared_slot_limiting(client):
    response = client.post("/precheck", json=SHARED)
    assert response.status_code == 200
    body = response.json()
    assert body["feasible"] is True
    # each row has 2 cells (one per hole) but only 1 cell/s of shared slot
    assert body["seconds_per_row"] == 2
    assert body["limiting_rows"] == [2, 1, 0]
    assert body["comparison"]["pooled_seconds"] == 2
    assert body["comparison"]["per_pocket_seconds"] == 1
    assert body["comparison"]["shared_slots_binding"] is True
    assert body["comparison"]["binding_rows"] == [0, 1, 2]


def test_precheck_per_pocket_policy(client):
    payload = dict(SHARED, sharing_policy="per_pocket")
    body = client.post("/precheck", json=payload).json()
    assert body["seconds_per_row"] == 1
    assert body["sharing_policy"] == "per_pocket"
    # the comparison block is policy independent
    assert body["comparison"]["pooled_seconds"] == 2


def test_precheck_blocked_reports_row_and_cells(client):
    payload = {
        "mask": ["#.#", "#.#"],
        "slots": [{"slot_id": "S", "cells": [[0, 0]], "displacement": 1}],
    }
    body = client.post("/precheck", json=payload).json()
    assert body["feasible"] is False
    assert body["seconds_per_row"] is None
    assert body["blocked_row"] == 1
    assert body["blocked_pour_step"] == 0
    assert body["blocked_row_cells"] == [[1, 2]]
    assert body["blocked_cells"] == [[0, 2], [1, 2]]
    assert body["limiting_rows"] == []


def test_mask_character_variants(client):
    for ch in ("#", "X", "1"):
        body = client.post(
            "/precheck", json={"mask": [ch], "slots": [{"slot_id": "S", "cells": [[0, 0]], "displacement": 1}]}
        ).json()
        assert body["seconds_per_row"] == 1


@pytest.mark.parametrize(
    "payload, message",
    [
        ({"mask": []}, "mask"),
        ({"mask": ["#" * 33]}, "32"),
        ({"mask": ["#"] * 33}, "32"),
        ({"mask": ["##", "#"]}, "列"),
        ({"mask": ["?"]}, "unsupported character"),
        ({"mask": ["#"], "slots": [{"slot_id": "S", "cells": [[0, 0]], "displacement": -1}]}, "displacement"),
        ({"mask": ["#"], "slots": [{"slot_id": "", "cells": [[0, 0]], "displacement": 1}]}, "slot_id"),
        (
            {"mask": ["#" * 17], "slots": [
                {"slot_id": f"s{i}", "cells": [[0, i]], "displacement": 1} for i in range(17)
            ]},
            "16",
        ),
        ({"mask": ["#"], "slots": [{"slot_id": "S", "cells": [], "displacement": 1}]}, "cells"),
        ({"mask": ["#"], "slots": [{"slot_id": "S", "cells": [[0, 0]], "displacement": 1, "extra": 1}]}, "extra"),
        ({"mask": ["#"], "sharing_policy": "magic"}, "sharing_policy"),
    ],
)
def test_precheck_validation_errors(client, payload, message):
    response = client.post("/precheck", json=payload)
    assert response.status_code == 422
    assert message in response.text


def test_precheck_rejects_slot_on_solid_cell(client):
    response = client.post(
        "/precheck",
        json={"mask": ["#."], "slots": [{"slot_id": "S", "cells": [[0, 1]], "displacement": 1}]},
    )
    assert response.status_code == 422
    assert "not a cavity cell" in response.text


# ---------------------------------------------------------------------------
# Registrations: blocked keeps the record, patching recomputes
# ---------------------------------------------------------------------------

def test_registration_kept_even_when_pour_cannot_vent(client):
    payload = {
        "mask": ["##"],
        "slots": [{"slot_id": "S", "cells": [[0, 0]], "displacement": 1}],
    }
    created = client.post("/registrations", json=payload)
    assert created.status_code == 201
    body = created.json()
    assert body["result"]["feasible"] is True
    reg_id = body["id"]

    patched = client.patch(f"/registrations/{reg_id}/slots/S", json={"blocked": True})
    assert patched.status_code == 200
    after = patched.json()
    assert after["result"]["feasible"] is False
    assert after["result"]["blocked_row"] == 0
    assert after["slots"][0]["blocked"] is True
    # registration survives and is still listed
    listing = client.get("/registrations").json()["registrations"]
    assert any(item["id"] == reg_id for item in listing)


def test_patch_displacement_recomputes_seconds(client):
    created = client.post("/registrations", json=SHARED).json()
    reg_id = created["id"]
    assert created["result"]["seconds_per_row"] == 2

    faster = client.patch(
        f"/registrations/{reg_id}/slots/S", json={"displacement": 4}
    ).json()
    assert faster["result"]["seconds_per_row"] == 1
    assert faster["result"]["comparison"]["pooled_seconds"] == 1

    slower = client.patch(
        f"/registrations/{reg_id}/slots/S", json={"displacement": 1}
    ).json()
    assert slower["result"]["seconds_per_row"] == 2


def test_patch_then_unblock_restores_previous_result(client):
    created = client.post("/registrations", json=SHARED).json()
    reg_id = created["id"]
    client.patch(f"/registrations/{reg_id}/slots/S", json={"blocked": True})
    restored = client.patch(
        f"/registrations/{reg_id}/slots/S", json={"blocked": False}
    ).json()
    assert restored["result"]["seconds_per_row"] == 2


def test_patch_unknown_registration_is_404(client):
    response = client.patch("/registrations/nope/slots/S", json={"displacement": 1})
    assert response.status_code == 404


def test_patch_unknown_slot_is_404(client):
    reg_id = client.post("/registrations", json=SHARED).json()["id"]
    response = client.patch(f"/registrations/{reg_id}/slots/ZZZ", json={"displacement": 1})
    assert response.status_code == 404
    assert "ZZZ" in response.text


def test_patch_with_no_fields_is_422(client):
    reg_id = client.post("/registrations", json=SHARED).json()["id"]
    response = client.patch(f"/registrations/{reg_id}/slots/S", json={})
    assert response.status_code == 422


def test_get_registration_roundtrip(client):
    created = client.post("/registrations", json=SHARED).json()
    fetched = client.get(f"/registrations/{created['id']}").json()
    assert fetched["mask"] == SHARED["mask"]
    assert fetched["result"]["seconds_per_row"] == created["result"]["seconds_per_row"]


def test_get_unknown_registration_is_404(client):
    assert client.get("/registrations/nope").status_code == 404


def test_create_rejects_invalid_geometry_without_storing(client):
    before = len(client.get("/registrations").json()["registrations"])
    response = client.post("/registrations", json={"mask": ["#?"]})
    assert response.status_code == 422
    after = len(client.get("/registrations").json()["registrations"])
    assert after == before


# ---------------------------------------------------------------------------
# Size limits
# ---------------------------------------------------------------------------

def test_full_32x32_mask_is_accepted(client):
    mask = ["#" * 32 for _ in range(32)]
    body = client.post(
        "/precheck",
        json={"mask": mask, "slots": [{"slot_id": "S", "cells": [[0, 0]], "displacement": 1}]},
    ).json()
    assert body["feasible"] is True
    assert body["seconds_per_row"] == 32


def test_16_slots_are_accepted(client):
    slots = [{"slot_id": f"s{i}", "cells": [[0, i]], "displacement": 1} for i in range(16)]
    body = client.post("/precheck", json={"mask": ["#" * 16], "slots": slots}).json()
    assert body["seconds_per_row"] == 1
