"""A person's key goes to a maker's API only: never to the host of a finished file.

Every cloud maker Kiln finds by its key (``kiln.generation.registry``) is
downloaded here with a key set and its finished file on another host.  The
request for the file carries no credential and the key is in none of its
headers, while the requests to the maker's API do carry it, so a case that
never used the key cannot pass.  Every such key is also one Kiln hides from
its logs.  All HTTP is stubbed.
"""

from __future__ import annotations

import sys
from urllib.parse import urlparse

import pytest
import responses

from kiln.generation.base import GenerationError
from kiln.generation.registry import _ENV_PROVIDER_MAP

KEY = "a-persons-key-never-for-file-hosts"
FILE_HOST = "files.example.test"


def _meshy(file_status: int = 200):
    from kiln.generation.meshy import _BASE_URL, MeshyProvider

    task = "task-key-meshy"
    file_url = f"https://{FILE_HOST}/m/model.glb?sig=1"
    responses.add(responses.GET, f"{_BASE_URL}/text-to-3d/{task}", json={
        "id": task, "type": "text-to-3d-refine", "status": "SUCCEEDED", "progress": 100,
        "model_urls": {"glb": file_url},
    })
    responses.add(responses.GET, file_url, body=b"\x00" * 64, status=file_status)
    return MeshyProvider(api_key=KEY), task


def _tripo(file_status: int = 200):
    from kiln.generation.tripo3d import _BASE_URL, Tripo3DProvider

    task = "task-key-tripo"
    file_url = f"https://{FILE_HOST}/t/model.glb?sig=2"
    responses.add(responses.GET, f"{_BASE_URL}/tasks/{task}", json={"code": 0, "data": {
        "task_id": task, "type": "text_to_model", "status": "success", "progress": 100,
        "output": {"model_url": file_url},
    }})
    responses.add(responses.GET, file_url, body=b"\x00" * 64, status=file_status)
    return Tripo3DProvider(api_key=KEY), task


#: One case per cloud maker, by class name: lays the maker's answers for a
#: finished job (its file host answering *file_status*) and returns the
#: provider and the job's id.
CASES = {"MeshyProvider": _meshy, "Tripo3DProvider": _tripo}


@pytest.fixture(autouse=True)
def _a_plain_install(monkeypatch):
    # The provider's own memory, not a deployment's job store.
    monkeypatch.setitem(sys.modules, "kiln_pro.hosted_generation_jobs", None)


def test_every_cloud_maker_has_a_case():
    assert set(CASES) == {class_name for _module, class_name in _ENV_PROVIDER_MAP.values()}


@pytest.mark.parametrize("maker", sorted(CASES))
@responses.activate
def test_the_finished_file_is_fetched_without_the_key(maker, tmp_path):
    provider, job_id = CASES[maker]()

    result = provider.download_result(job_id, output_dir=str(tmp_path))

    assert result.file_size_bytes == 64
    to_files = [c.request for c in responses.calls if urlparse(c.request.url).hostname == FILE_HOST]
    to_api = [c.request for c in responses.calls if urlparse(c.request.url).hostname != FILE_HOST]
    assert to_files, "the download never reached the file host"
    assert to_api and all(r.headers.get("Authorization") == f"Bearer {KEY}" for r in to_api)
    for request in to_files:
        assert "Authorization" not in request.headers
        assert not any(KEY in str(value) for value in request.headers.values())


@pytest.mark.parametrize("maker", sorted(CASES))
@responses.activate
def test_a_link_past_its_time_is_said_and_carries_no_key(maker, tmp_path):
    provider, job_id = CASES[maker](file_status=403)

    with pytest.raises(GenerationError) as refused:
        provider.download_result(job_id, output_dir=str(tmp_path))

    assert refused.value.code == "RESULT_EXPIRED"
    assert provider.display_name in str(refused.value)
    asked = [c.request for c in responses.calls if urlparse(c.request.url).hostname == FILE_HOST]
    assert asked and all("Authorization" not in r.headers for r in asked)


def test_every_cloud_makers_key_is_hidden_from_the_logs():
    from kiln import server

    assert set(_ENV_PROVIDER_MAP) <= set(server._SECRET_ENV_VARS)
