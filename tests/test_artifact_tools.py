"""Tests for the store_artifact / get_artifact MCP tools and artifact:// resource."""

from __future__ import annotations

import asyncio
import json
import os
import time

import pytest
from pydantic import ValidationError

from skill_orchestrator_mcp import server
from skill_orchestrator_mcp.models import (
    ExecuteCodeInput,
    GetArtifactInput,
    ReturnMode,
    StoreArtifactInput,
)

from .conftest import Storage


async def test_store_then_get_artifact_chunked(storage: Storage) -> None:
    ref = json.loads(await server.store_artifact(StoreArtifactInput(content="0123456789", name="digits")))

    first = json.loads(await server.get_artifact(GetArtifactInput(artifact_id=ref["artifact_id"], limit=4)))
    rest = json.loads(
        await server.get_artifact(GetArtifactInput(artifact_id=ref["artifact_id"], start=first["next_start"], limit=100))
    )

    assert first["chunk"] == "0123" and first["done"] is False
    assert rest["chunk"] == "456789" and rest["done"] is True
    assert first["meta"]["name"] == "digits"
    assert list(storage.artifacts_dir.glob(f"{ref['artifact_id']}.*"))


async def test_get_artifact_unknown_id(storage: Storage) -> None:
    payload = json.loads(await server.get_artifact(GetArtifactInput(artifact_id="missing")))
    assert "not found" in payload["error"]


async def test_artifact_resource_preview(storage: Storage) -> None:
    ref = json.loads(await server.store_artifact(StoreArtifactInput(content="y" * 12_000)))

    payload = json.loads(server.get_artifact_resource(ref["artifact_id"]))
    missing = json.loads(server.get_artifact_resource("nope"))

    assert len(payload["preview"]) == 10_000
    assert payload["preview_truncated"] is True
    assert "error" in missing


def test_artifact_input_validation() -> None:
    with pytest.raises(ValidationError):
        StoreArtifactInput(content="")
    with pytest.raises(ValidationError):
        StoreArtifactInput(content="x", ttl_seconds=0)
    with pytest.raises(ValidationError):
        GetArtifactInput(artifact_id="a", limit=200_001)


async def test_old_run_output_is_cleaned_up_by_later_runs(
    storage: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> str:
        out = await server.execute_code(ExecuteCodeInput(code="1", return_mode=ReturnMode.HANDLE))
        return str(json.loads(out)["artifact_id"])

    def age(artifact_id: str) -> None:
        year_ago = time.time() - 365 * 86400
        os.utime(storage.artifacts_dir / f"{artifact_id}.meta.json", (year_ago, year_ago))

    monkeypatch.setattr(server, "_last_artifact_sweep_monotonic", time.monotonic())
    old, remembered = await run(), await run()
    server._save_state("default", {"last_report": remembered})
    stored = json.loads(await server.store_artifact(StoreArtifactInput(content="mine")))["artifact_id"]
    for artifact_id in (old, remembered, stored):
        age(artifact_id)

    monkeypatch.setattr(server, "_last_artifact_sweep_monotonic", None)
    await run()

    old_path = storage.artifacts_dir / f"{old}.data"
    deadline = time.monotonic() + 10
    while old_path.exists() and time.monotonic() < deadline:
        await asyncio.sleep(0.02)
    assert not old_path.exists()
    assert server.ARTIFACT_STORE.get_meta(remembered) and server.ARTIFACT_STORE.get_meta(stored)
