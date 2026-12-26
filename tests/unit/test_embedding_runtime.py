"""The packaged encoder must stay private, lazy and strictly local."""

import http.client
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest
from sd_mcp_server.knowledge import embedding


@pytest.fixture
def backend(monkeypatch):
    process = Mock(pid=23)
    process.poll.return_value = None
    spawn = Mock(return_value=process)
    verify = Mock()
    job = Mock()
    monkeypatch.setattr(embedding, "verify_runtime", verify)
    monkeypatch.setattr(embedding, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(embedding, "_windows_job", Mock(return_value=job))
    monkeypatch.setattr(embedding.subprocess, "Popen", spawn)
    monkeypatch.setattr(embedding.subprocess, "CREATE_NO_WINDOW", 8, raising=False)
    worker = embedding.BekkoEncoder()
    vector = [3, 4] + [0] * (embedding.DIMENSION - 2)
    requests = []

    def request(path, payload=None):
        if path == "/health":
            return {"status": "ok"}
        if path == "/v1/models":
            return {
                "data": [{"id": worker._alias, "meta": {"n_embd": embedding.DIMENSION}}]
            }
        assert path == "/v1/embeddings"
        requests.append(payload)
        return {"data": [{"embedding": vector}]}

    monkeypatch.setattr(worker, "_request", request)
    try:
        yield SimpleNamespace(
            worker=worker,
            spawn=spawn,
            process=process,
            verify=verify,
            job=job,
            requests=requests,
            vector=vector,
        )
    finally:
        worker.close()


def test_private_cpu_worker_reuses_raw_input_for_both_roles(backend, monkeypatch):
    monkeypatch.setenv("LLAMA_ARG_HOST", "0.0.0.0")
    monkeypatch.setenv("LLAMA_API_KEY", "unrelated")
    monkeypatch.setenv("SD_MCP_HTTP_TOKEN", "other")
    b = backend
    b.spawn.assert_not_called()
    b.verify.assert_not_called()
    text = "金属边缘\nBrushed metal"
    doc = b.worker.encode(text)
    query = b.worker.encode(text, query=True)
    assert query.dtype == np.float32
    np.testing.assert_allclose(query[:2], [0.6, 0.8])
    np.testing.assert_array_equal(doc, query)
    assert (
        b.requests
        == [{"input": text, "model": b.worker._alias, "encoding_format": "float"}] * 2
    )

    b.verify.assert_called_once_with()
    b.spawn.assert_called_once()
    args = b.spawn.call_args.args[0]
    kwargs = b.spawn.call_args.kwargs
    assert args[0] == str(embedding.ASSETS / "win-x64" / "llama-server.exe")
    assert {
        "--offline",
        "--no-ui",
        "--no-slots",
        "--embedding",
        "--no-cache-prompt",
    } <= set(args)
    expected = {
        "--host": "127.0.0.1",
        "-m": str(embedding.ASSETS / "model.gguf"),
        "--pooling": "mean",
        "--embd-normalize": "2",
        "-ngl": "0",
        "-t": "8",
        "-tb": "8",
        "-np": "1",
        "-c": "1024",
        "-b": "1024",
        "-ub": "1024",
    }
    for key, value in expected.items():
        assert args[args.index(key) + 1] == value
    assert kwargs["creationflags"] == embedding.subprocess.CREATE_NO_WINDOW
    assert kwargs["env"]["LLAMA_API_KEY"] not in ("", "unrelated", *args)
    assert not {"LLAMA_ARG_HOST", "SD_MCP_HTTP_TOKEN"} & kwargs["env"].keys()
    b.worker.close()
    b.worker.close()
    b.process.terminate.assert_called_once()
    b.job.Close.assert_called_once()


def test_invalid_package_never_launches_a_process(backend):
    backend.verify.side_effect = ValueError("unexpected local model")
    with pytest.raises(RuntimeError, match="inference failed"):
        backend.worker.encode("test")
    backend.spawn.assert_not_called()


def test_wrong_listener_never_receives_a_prompt(backend, monkeypatch):
    request = Mock(
        side_effect=[
            {"status": "ok"},
            {"data": [{"id": "other", "meta": {"n_embd": embedding.DIMENSION}}]},
        ]
    )
    monkeypatch.setattr(backend.worker, "_request", request)
    with pytest.raises(RuntimeError, match="inference failed"):
        backend.worker.encode("test")
    assert [c.args for c in request.call_args_list] == [("/health",), ("/v1/models",)]
    backend.process.terminate.assert_called_once()
    backend.job.Close.assert_called_once()


def test_startup_timeout_stops_the_worker(backend, monkeypatch):
    monkeypatch.setattr(embedding, "_START_TIMEOUT", 0)
    with pytest.raises(RuntimeError, match="inference failed"):
        backend.worker.encode("test")
    backend.process.terminate.assert_called_once()
    backend.job.Close.assert_called_once()


@pytest.mark.parametrize(
    "bad", [[0], [0] * 384, [float("nan")] * 384, [float("inf")] * 384]
)
def test_invalid_embedding_discards_worker(backend, bad):
    backend.vector[:] = bad
    with pytest.raises(RuntimeError, match="inference failed"):
        backend.worker.encode("test")
    assert backend.worker._process is None and not backend.worker._token
    backend.process.terminate.assert_called_once()
    backend.job.Close.assert_called_once()


@pytest.mark.skipif(sys.platform != "win32", reason="Bundled Windows x64 CPU backend")
def test_packaged_worker_requires_auth_and_closes():
    worker = embedding.BekkoEncoder()
    try:
        text = "metallic surface"
        vector = worker.encode(text, query=True)
        proc = worker._process
        assert proc.poll() is None
        assert vector.shape == (embedding.DIMENSION,)
        assert np.linalg.norm(vector) == pytest.approx(1.0)
        conn = http.client.HTTPConnection("127.0.0.1", worker._port, timeout=3)
        try:
            conn.request(
                "POST",
                "/v1/embeddings",
                body=b'{"input":"test"}',
                headers={"Content-Type": "application/json"},
            )
            assert conn.getresponse().status == 401
        finally:
            conn.close()
        assert float(worker.encode(text) @ vector) > 0.999
        assert worker._process is proc
    finally:
        worker.close()
    assert proc.poll() is not None
