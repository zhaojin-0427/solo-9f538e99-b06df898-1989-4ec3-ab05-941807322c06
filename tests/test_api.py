from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from app import service
from app.main import app
from app.model import ModelError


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
# PATCH merge semantics and concurrency
# ---------------------------------------------------------------------------

def test_patch_merges_only_the_fields_it_carries(client):
    reg_id = client.post("/registrations", json=SHARED).json()["id"]
    url = f"/registrations/{reg_id}/slots/S"

    # workstation 1 changes only the displacement
    body = client.patch(url, json={"displacement": 7}).json()
    assert body["slots"][0]["displacement"] == 7
    assert body["slots"][0]["blocked"] is False

    # workstation 2 changes only the blocked flag; the displacement must stay
    body = client.patch(url, json={"blocked": True}).json()
    assert body["slots"][0]["displacement"] == 7
    assert body["slots"][0]["blocked"] is True

    # and the merged state is what a fresh read returns
    fetched = client.get(f"/registrations/{reg_id}").json()
    assert fetched["slots"][0]["displacement"] == 7
    assert fetched["slots"][0]["blocked"] is True
    assert fetched["result"]["feasible"] is False


def test_revision_increases_with_each_save(client):
    reg_id = client.post("/registrations", json=SHARED).json()["id"]
    url = f"/registrations/{reg_id}/slots/S"
    first = client.patch(url, json={"displacement": 3}).json()
    second = client.patch(url, json={"blocked": True}).json()
    assert first["revision"] == 2
    assert second["revision"] == 3
    assert client.get(f"/registrations/{reg_id}").json()["revision"] == 3


def test_concurrent_slot_patches_do_not_lose_updates(client, monkeypatch):
    """Two workstations patch displacement and blocked at the same time.

    Every request must merge only its own fields into the latest committed
    state; a later save may not revert the other field.
    """
    original = service.run_evaluation

    def slowing(mask, slots, policy):
        time.sleep(0.02)  # widen the read-modify-write window
        return original(mask, slots, policy)

    reg_id = client.post("/registrations", json=SHARED).json()["id"]
    monkeypatch.setattr(service, "run_evaluation", slowing)
    url = f"/registrations/{reg_id}/slots/S"

    def worker(i):
        if i % 2 == 0:
            response = client.patch(url, json={"displacement": 7})
        else:
            response = client.patch(url, json={"blocked": True})
        assert response.status_code == 200
        return i, response.json()

    with ThreadPoolExecutor(max_workers=8) as pool:
        outcomes = list(pool.map(worker, range(16)))

    # every response reflects its own save: distinct revisions, own field applied
    revisions = [body["revision"] for _, body in outcomes]
    assert len(set(revisions)) == len(outcomes)
    for i, body in outcomes:
        slot = body["slots"][0]
        if i % 2 == 0:
            assert slot["displacement"] == 7
        else:
            assert slot["blocked"] is True

    # the final committed state keeps both fields
    final = client.get(f"/registrations/{reg_id}").json()
    assert final["slots"][0]["displacement"] == 7
    assert final["slots"][0]["blocked"] is True
    assert final["result"]["feasible"] is False
    assert final["revision"] == max(revisions)


def _blocking_evaluation(monkeypatch, marker, entered, release):
    """Run recomputes normally except the marked one, which pauses."""
    original = service.run_evaluation

    def wrapper(mask, slots, policy):
        if any(s.displacement == marker for s in slots):
            entered.set()
            assert release.wait(timeout=10)
        return original(mask, slots, policy)

    monkeypatch.setattr(service, "run_evaluation", wrapper)


def test_read_during_recompute_returns_last_effective_state(client, monkeypatch):
    reg_id = client.post("/registrations", json=SHARED).json()["id"]
    before = client.get(f"/registrations/{reg_id}").json()
    assert before["revision"] == 1

    entered = threading.Event()
    release = threading.Event()
    _blocking_evaluation(monkeypatch, marker=999, entered=entered, release=release)

    outcome = {}

    def do_patch():
        outcome["response"] = client.patch(
            f"/registrations/{reg_id}/slots/S", json={"displacement": 999}
        )

    thread = threading.Thread(target=do_patch)
    thread.start()
    assert entered.wait(timeout=5)
    try:
        # while the recompute is still running, the last effective pair is served
        during = client.get(f"/registrations/{reg_id}").json()
        assert during["revision"] == 1
        assert during["slots"][0]["displacement"] == 1
        assert during["result"]["seconds_per_row"] == 2
    finally:
        release.set()
    thread.join(timeout=10)

    saved = outcome["response"].json()
    assert outcome["response"].status_code == 200
    assert saved["revision"] == 2
    assert saved["slots"][0]["displacement"] == 999
    after = client.get(f"/registrations/{reg_id}").json()
    assert after["revision"] == 2
    assert after["slots"][0]["displacement"] == 999


def test_other_registration_modifiable_during_recompute(client, monkeypatch):
    reg_a = client.post("/registrations", json=SHARED).json()["id"]
    reg_b = client.post("/registrations", json=SHARED).json()["id"]

    entered = threading.Event()
    release = threading.Event()
    _blocking_evaluation(monkeypatch, marker=999, entered=entered, release=release)

    outcome = {}

    def do_patch():
        outcome["response"] = client.patch(
            f"/registrations/{reg_a}/slots/S", json={"displacement": 999}
        )

    thread = threading.Thread(target=do_patch)
    thread.start()
    assert entered.wait(timeout=5)
    try:
        # registration B is not affected by A's ongoing recompute
        other = client.patch(f"/registrations/{reg_b}/slots/S", json={"displacement": 4})
        assert other.status_code == 200
        assert other.json()["result"]["seconds_per_row"] == 1
    finally:
        release.set()
    thread.join(timeout=10)
    assert outcome["response"].status_code == 200


def test_failed_recompute_rolls_back_only_this_request(client, monkeypatch):
    reg_id = client.post("/registrations", json=SHARED).json()["id"]
    before = client.get(f"/registrations/{reg_id}").json()

    original = service.run_evaluation

    def failing(mask, slots, policy):
        if any(s.displacement == 555 for s in slots):
            raise ModelError("injected recompute failure")
        return original(mask, slots, policy)

    monkeypatch.setattr(service, "run_evaluation", failing)

    failed = client.patch(f"/registrations/{reg_id}/slots/S", json={"displacement": 555})
    assert failed.status_code == 422
    assert "injected recompute failure" in failed.text

    # the registration keeps its last effective values and conclusions
    after = client.get(f"/registrations/{reg_id}").json()
    assert after["revision"] == before["revision"]
    assert after["slots"] == before["slots"]
    assert after["result"]["seconds_per_row"] == before["result"]["seconds_per_row"]

    # and the next save goes through unaffected
    ok = client.patch(f"/registrations/{reg_id}/slots/S", json={"displacement": 4})
    assert ok.status_code == 200
    assert ok.json()["revision"] == before["revision"] + 1
    assert ok.json()["result"]["seconds_per_row"] == 1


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
