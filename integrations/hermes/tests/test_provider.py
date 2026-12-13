import json
import sys
from typing import cast

import pytest
from hlm.client import HLMClient


def _install_host(monkeypatch):
    del monkeypatch
    return sys.modules["agent.memory_provider"].MemoryProvider


def test_provider_profile_lifecycle_and_tools(monkeypatch, tmp_path):
    home = tmp_path / "profile-a"
    (home / "plugins" / "hlm").mkdir(parents=True)
    host_base = _install_host(monkeypatch)
    sys.path.insert(0, str(__import__("pathlib").Path(__file__).parents[1]))
    from hlm import HLMProvider

    monkeypatch.setattr(
        "hlm.build_profile_secret_scope",
        lambda path: {"HLM_TOKEN": f"token:{path}"},
    )

    provider = HLMProvider()
    calls = []

    class Client:
        def __getattr__(self, method):
            def invoke(*args, **kwargs):
                calls.append((method, args, kwargs))
                return {
                    "selected_memories": [
                        {"title": "context", "excerpt": "context", "path": "context.md"}
                    ]
                }

            return invoke

    monkeypatch.setattr("hlm.HLMClient", lambda *args, **kwargs: Client())
    assert isinstance(provider, host_base)
    assert provider.name == "hlm"
    assert provider.is_available() is True
    provider.initialize("session", hermes_home=str(home))
    assert provider._client is not None
    assert provider.prefetch("topic") == "## context\ncontext\nSource: context.md"
    names = {schema["function"]["name"] for schema in provider.get_tool_schemas()}
    assert names == {
        "hlm_query",
        "hlm_get_note",
        "hlm_get_notes_batch",
        "hlm_propose_write",
        "hlm_propose_folder",
        "hlm_pending_proposals",
    }
    pending_schema = next(
        schema["function"]["parameters"]
        for schema in provider.get_tool_schemas()
        if schema["function"]["name"] == "hlm_pending_proposals"
    )
    assert pending_schema["properties"]["before_id"] == {
        "type": "integer",
        "minimum": 1,
    }
    result = json.loads(provider.handle_tool_call("hlm_query", {"query": "q"}))
    assert result["selected_memories"][0]["title"] == "context"
    pending = json.loads(provider.handle_tool_call("hlm_pending_proposals", {}))
    assert calls[-1] == ("pending_proposals", (20, None), {})
    assert pending["review_url"] == "http://127.0.0.1:8765"
    assert (
        pending["review_instructions"]
        == "Open HLM and select Approvals in the navigation."
    )
    assert all("approve" not in name and "reject" not in name for name in names)


def test_batch_note_tool_passes_paths_and_returns_per_path_results():
    from hlm import HLMProvider

    paths = ["A.md", "missing.md"]
    results = [
        {"path": "A.md", "ok": True, "content": "full note", "revision": "r1"},
        {"path": "missing.md", "ok": False, "error": "unavailable"},
    ]

    class Client:
        def get_notes_batch(self, requested_paths):
            assert requested_paths == paths
            return results

    provider = HLMProvider()
    provider._client = cast(HLMClient, Client())
    result = json.loads(
        provider.handle_tool_call("hlm_get_notes_batch", {"paths": paths})
    )
    assert result == results


def test_availability_does_not_make_network_call(monkeypatch):
    _install_host(monkeypatch)
    sys.path.insert(0, str(__import__("pathlib").Path(__file__).parents[1]))
    from hlm import HLMProvider

    assert HLMProvider().is_available() is True


def test_profiles_use_profile_scoped_credentials_and_config(monkeypatch, tmp_path):
    _install_host(monkeypatch)
    from hlm import HLMProvider

    monkeypatch.setattr(
        "hlm.build_profile_secret_scope",
        lambda path: {"HLM_TOKEN": f"token:{path}"},
    )

    clients = []

    class CapturingClient:
        def __init__(self, base_url, token, timeout=30):
            clients.append((base_url, token))

    monkeypatch.setattr("hlm.HLMClient", CapturingClient)
    homes = [tmp_path / "one", tmp_path / "two"]
    for index, home in enumerate(homes):
        plugin = home / "plugins" / "hlm"
        plugin.mkdir(parents=True)
        (plugin / "config.json").write_text(
            json.dumps({"base_url": f"https://hlm-{index}.example"}), encoding="utf-8"
        )
        HLMProvider().initialize("session", hermes_home=str(home))

    assert clients == [
        ("https://hlm-0.example", f"token:{homes[0]}"),
        ("https://hlm-1.example", f"token:{homes[1]}"),
    ]


def test_missing_profile_token_fails_closed(monkeypatch, tmp_path):
    _install_host(monkeypatch)
    from hlm import HLMProvider

    monkeypatch.setattr("hlm.build_profile_secret_scope", lambda _home: {})
    home = tmp_path / "empty"
    (home / "plugins" / "hlm").mkdir(parents=True)
    provider = HLMProvider()
    assert provider.is_available() is True
    with pytest.raises(RuntimeError, match="HLM_TOKEN"):
        provider.initialize("session", hermes_home=str(home))


def test_prefetch_formats_only_selected_memory_context(monkeypatch):
    from hlm import HLMProvider

    provider = HLMProvider()

    class Client:
        def query(self, _query):
            return {
                "selected_memories": [
                    {
                        "title": "Decision",
                        "excerpt": "Keep it simple.",
                        "path": "Notes/decision.md",
                    }
                ],
                "trace": {"private": "trace"},
                "excluded": [{"path": "hidden.md"}],
            }

    provider._client = cast(HLMClient, Client())
    context = provider.prefetch("decision")
    assert context == "## Decision\nKeep it simple.\nSource: Notes/decision.md"
    assert "trace" not in context
    assert "excluded" not in context


def test_prefetch_empty_selection_is_empty_but_failures_raise():
    from hlm import HLMProvider

    provider = HLMProvider()

    class EmptyClient:
        def query(self, _query):
            return {"selected_memories": []}

    provider._client = cast(HLMClient, EmptyClient())
    assert provider.prefetch("none") == ""

    class FailedClient:
        def query(self, _query):
            raise RuntimeError("HLM unavailable")

    provider._client = cast(HLMClient, FailedClient())
    with pytest.raises(RuntimeError, match="HLM unavailable"):
        provider.prefetch("none")


def test_prefetch_forwards_query_without_adding_profile_or_session_context():
    from hlm import HLMProvider

    provider = HLMProvider()
    queries = []

    class Client:
        def query(self, query):
            queries.append(query)
            return {"selected_memories": []}

    provider._client = cast(HLMClient, Client())
    assert provider.prefetch("  exact query / no inferred project  ") == ""
    assert queries == ["  exact query / no inferred project  "]


def test_proposal_tool_returns_pending_status_without_approval_tools():
    from hlm import HLMProvider

    provider = HLMProvider()
    seen_cursors = []

    class Client:
        def propose_write(self, path, content):
            return {
                "id": 1,
                "status": "pending",
                "path": path,
                "operation": "create",
                "requested_at": "now",
            }

        def pending_proposals(self, limit=20, before_id=None):
            assert limit == 20
            seen_cursors.append(before_id)
            return {
                "proposals": [
                    {
                        "id": 1,
                        "status": "pending",
                        "path": "New.md",
                        "operation": "create",
                        "requested_at": "now",
                    }
                ],
                "next_before_id": None,
            }

    provider._client = cast(HLMClient, Client())
    schemas = provider.get_tool_schemas()
    names = {schema["function"]["name"] for schema in schemas}
    assert not any("approve" in name or "reject" in name for name in names)
    submitted = json.loads(
        provider.handle_tool_call(
            "hlm_propose_write", {"path": "New.md", "content": "body"}
        )
    )
    assert submitted["status"] == "pending"
    pending = json.loads(provider.handle_tool_call("hlm_pending_proposals", {}))
    assert pending["proposals"][0]["status"] == "pending"
    pending = json.loads(
        provider.handle_tool_call("hlm_pending_proposals", {"before_id": 42})
    )
    assert pending["proposals"][0]["status"] == "pending"
    assert seen_cursors == [None, 42]
    assert (
        pending["review_instructions"]
        == "Open HLM and select Approvals in the navigation."
    )


def test_timeout_seconds_from_config_is_forwarded_to_client(monkeypatch, tmp_path):
    _install_host(monkeypatch)
    from hlm import HLMProvider

    seen: dict[str, object] = {}

    class CapturingClient:
        def __init__(self, base_url, token, timeout=30):
            seen["timeout"] = timeout

    monkeypatch.setattr(
        "hlm.build_profile_secret_scope", lambda path: {"HLM_TOKEN": "token"}
    )
    monkeypatch.setattr("hlm.HLMClient", CapturingClient)
    home = tmp_path / "profile"
    (home / "plugins" / "hlm").mkdir(parents=True)
    (home / "plugins" / "hlm" / "config.json").write_text(
        json.dumps({"base_url": "http://localhost:8765", "timeout_seconds": 5}),
        encoding="utf-8",
    )

    HLMProvider().initialize("session", hermes_home=str(home))
    assert seen["timeout"] == 5.0


def test_timeout_defaults_to_30_when_unset(monkeypatch, tmp_path):
    _install_host(monkeypatch)
    from hlm import HLMProvider

    seen: dict[str, object] = {}

    class CapturingClient:
        def __init__(self, base_url, token, timeout=30):
            seen["timeout"] = timeout

    monkeypatch.setattr(
        "hlm.build_profile_secret_scope", lambda path: {"HLM_TOKEN": "token"}
    )
    monkeypatch.setattr("hlm.HLMClient", CapturingClient)
    home = tmp_path / "profile"
    (home / "plugins" / "hlm").mkdir(parents=True)

    HLMProvider().initialize("session", hermes_home=str(home))
    assert seen["timeout"] == 30.0


def test_prefetch_truncates_at_char_budget_and_notes_it():
    from hlm import HLMProvider

    provider = HLMProvider()

    class Client:
        def query(self, _query):
            return {
                "selected_memories": [
                    {"title": "A", "excerpt": "x" * 30, "path": "a.md"},
                    {"title": "B", "excerpt": "y" * 30, "path": "b.md"},
                ]
            }

    provider._client = cast(HLMClient, Client())
    provider._config = {"prefetch_char_budget": 60}
    text = provider.prefetch("q")
    # One 48-char block fits the 60-char budget; the second does not.
    assert "## A" in text
    assert "## B" not in text
    assert "truncated to 60 chars" in text
    assert "hlm_query / hlm_get_note" in text


def test_prefetch_budget_never_drops_the_first_block():
    from hlm import HLMProvider

    provider = HLMProvider()

    class Client:
        def query(self, _query):
            return {
                "selected_memories": [
                    {"title": "A", "excerpt": "x" * 500, "path": "a.md"},
                    {"title": "B", "excerpt": "y" * 10, "path": "b.md"},
                ]
            }

    provider._client = cast(HLMClient, Client())
    provider._config = {"prefetch_char_budget": 60}
    text = provider.prefetch("q")
    assert "## A" in text
    assert "## B" not in text
    assert "truncated to 60 chars" in text


def test_register_registers_the_hlm_provider(monkeypatch):
    _install_host(monkeypatch)
    import hlm

    registered = []

    class FakeContext:
        def register_memory_provider(self, provider):
            registered.append(provider)

    hlm.register(FakeContext())
    assert [type(p).__name__ for p in registered] == ["HLMProvider"]


def _config_only_profile(tmp_path, dashboard, legacy):
    home = tmp_path / "profile"
    if dashboard is not None:
        (home / "hlm").mkdir(parents=True)
        (home / "hlm" / "config.json").write_text(
            json.dumps({"base_url": dashboard}), encoding="utf-8"
        )
    if legacy is not None:
        (home / "plugins" / "hlm").mkdir(parents=True)
        (home / "plugins" / "hlm" / "config.json").write_text(
            json.dumps({"base_url": legacy}), encoding="utf-8"
        )
    return home


def _capture_base_url(monkeypatch):
    from hlm import HLMProvider

    seen: dict[str, object] = {}

    class CapturingClient:
        def __init__(self, base_url, token, timeout=30):
            seen["base_url"] = base_url

    monkeypatch.setattr(
        "hlm.build_profile_secret_scope", lambda path: {"HLM_TOKEN": "token"}
    )
    monkeypatch.setattr("hlm.HLMClient", CapturingClient)
    return HLMProvider, seen


def test_dashboard_config_path_wins_over_legacy(monkeypatch, tmp_path):
    _install_host(monkeypatch)
    provider_cls, seen = _capture_base_url(monkeypatch)
    home = _config_only_profile(tmp_path, "http://dashboard:8765", "http://legacy:8765")

    provider_cls().initialize("session", hermes_home=str(home))
    assert seen["base_url"] == "http://dashboard:8765"


def test_legacy_config_path_is_used_when_dashboard_absent(monkeypatch, tmp_path):
    _install_host(monkeypatch)
    provider_cls, seen = _capture_base_url(monkeypatch)
    home = _config_only_profile(tmp_path, None, "http://legacy:8765")

    provider_cls().initialize("session", hermes_home=str(home))
    assert seen["base_url"] == "http://legacy:8765"
