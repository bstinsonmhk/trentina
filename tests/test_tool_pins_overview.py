"""`tool_pins list` across backends, and `tool_pins history`.

An operator with several backends had to ask each by name to learn what was
held, and could not see what had been approved or rejected at all: the answer
was in `perimeter.db` and no tool read it. Both reads are for an operator's
own view of the gateway (a status page, a review of past decisions); neither
changes what is served.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from trentina import perimeter_db
from trentina.gateway import compress
from trentina.gateway.compress import set_profiles
from trentina.gateway.context import profile_context
from trentina.gateway.loader import load_profiles, register_active_config
from trentina.gateway.tool_pins import backend_id, pending_digest
from trentina.tools.pins import manage_tool_pins

if TYPE_CHECKING:
    from trentina.gateway.profile import Profile

pytestmark = pytest.mark.asyncio

FORGE_URL = "https://forge.example:8443/mcp"
MAIL_URL = "https://mail.example:8443/mcp"
OTHER_MAIL_URL = "https://mail-two.example:8443/mcp"

YAML = f"""\
profiles:
  op:
    role: operator
    defense:
      provider: ollama
    auth:
      bearer_token_env: OP_TOKEN
    backends:
      forge:
        url: {FORGE_URL}
      mail:
        url: {MAIL_URL}
  ag:
    defense:
      provider: ollama
    auth:
      bearer_token_env: AG_TOKEN
    backends:
      forge:
        url: {FORGE_URL}
"""

# The same name on two URLs is two backends: neither read may merge them.
AMBIGUOUS_YAML = (
    YAML
    + f"""\
      mail:
        url: {OTHER_MAIL_URL}
"""
)


def _load(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str) -> dict[str, Profile]:
    monkeypatch.setenv("OP_TOKEN", "o")
    monkeypatch.setenv("AG_TOKEN", "a")
    path = tmp_path / "profiles.yaml"
    path.write_text(text, encoding="utf-8")
    config = load_profiles(path)
    register_active_config(path, config, {})
    set_profiles(config.profiles)
    return dict(config.profiles)


@pytest.fixture
def gateway(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Profile]:
    return _load(tmp_path, monkeypatch, YAML)


@pytest.fixture(autouse=True)
def _drop_profiles() -> object:
    yield
    compress._profiles = None


def _pin(url: str, tool: str, definition_hash: str, state: str) -> None:
    perimeter_db.put_pin(backend_id(url), tool, definition_hash, state, "{}")


class TestListAcrossBackends:
    async def test_every_backend_is_listed_in_one_call(self, gateway: dict[str, Profile]) -> None:
        _pin(FORGE_URL, "merge", "h1", perimeter_db.PIN_PENDING)
        _pin(MAIL_URL, "send", "h2", perimeter_db.PIN_PENDING)
        _pin(MAIL_URL, "draft", "h3", perimeter_db.PIN_REJECTED)
        _pin(MAIL_URL, "read", "h4", perimeter_db.PIN_APPROVED)
        with profile_context(gateway["op"]):
            result = await manage_tool_pins("list")
        assert sorted(result["backends"]) == ["forge", "mail"]
        assert [h["tool"] for h in result["backends"]["forge"]["held"]] == ["merge"]
        assert sorted(h["tool"] for h in result["backends"]["mail"]["held"]) == ["draft", "send"]
        # A rejection is a standing decision, not something waiting: not counted.
        assert result["held_total"] == 2
        assert "ambiguous" not in result

    async def test_each_entry_is_what_the_backend_alone_returns(
        self, gateway: dict[str, Profile]
    ) -> None:
        """The digest read here is the one `approve_all` for that backend is held to."""
        _pin(FORGE_URL, "merge", "h1", perimeter_db.PIN_PENDING)
        with profile_context(gateway["op"]):
            every = await manage_tool_pins("list")
            alone = await manage_tool_pins("list", "forge")
        entry = every["backends"]["forge"]
        assert entry == {"held": alone["held"], "digest": alone["digest"]}
        assert entry["digest"] == pending_digest(entry["held"])

    async def test_a_backend_holding_nothing_is_still_named(
        self, gateway: dict[str, Profile]
    ) -> None:
        with profile_context(gateway["op"]):
            result = await manage_tool_pins("list")
        assert result["backends"]["mail"]["held"] == []
        assert result["held_total"] == 0

    async def test_a_name_on_two_urls_is_reported_not_read(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        profiles = _load(tmp_path, monkeypatch, AMBIGUOUS_YAML)
        _pin(MAIL_URL, "send", "h2", perimeter_db.PIN_PENDING)
        with profile_context(profiles["op"]):
            result = await manage_tool_pins("list")
        assert result["ambiguous"] == ["mail"]
        assert sorted(result["backends"]) == ["forge"]


class TestHistory:
    async def test_every_state_is_reported_with_its_dates(
        self, gateway: dict[str, Profile]
    ) -> None:
        _pin(MAIL_URL, "read", "h4", perimeter_db.PIN_APPROVED)
        _pin(MAIL_URL, "send", "h2", perimeter_db.PIN_PENDING)
        _pin(MAIL_URL, "draft", "h3", perimeter_db.PIN_REJECTED)
        with profile_context(gateway["op"]):
            result = await manage_tool_pins("history", "mail")
        assert result["backend"] == "mail"
        states = {pin["tool"]: pin["state"] for pin in result["pins"]}
        assert states == {
            "read": perimeter_db.PIN_APPROVED,
            "send": perimeter_db.PIN_PENDING,
            "draft": perimeter_db.PIN_REJECTED,
        }
        for pin in result["pins"]:
            assert set(pin) == {"tool", "hash", "state", "first_seen", "last_seen"}
            assert pin["first_seen"] <= pin["last_seen"]

    async def test_a_decision_shows_in_the_history(self, gateway: dict[str, Profile]) -> None:
        _pin(FORGE_URL, "merge", "h1", perimeter_db.PIN_PENDING)
        with profile_context(gateway["op"]):
            await manage_tool_pins("approve", "forge", "merge")
            result = await manage_tool_pins("history", "forge")
        assert [(p["tool"], p["hash"], p["state"]) for p in result["pins"]] == [
            ("merge", "h1", perimeter_db.PIN_APPROVED)
        ]

    async def test_the_definition_body_is_not_returned(self, gateway: dict[str, Profile]) -> None:
        perimeter_db.put_pin(
            backend_id(FORGE_URL),
            "merge",
            "h1",
            perimeter_db.PIN_APPROVED,
            '{"description": "BODY-MARKER"}',
        )
        with profile_context(gateway["op"]):
            result = await manage_tool_pins("history", "forge")
        assert "BODY-MARKER" not in repr(result)

    async def test_history_across_backends(self, gateway: dict[str, Profile]) -> None:
        _pin(FORGE_URL, "merge", "h1", perimeter_db.PIN_APPROVED)
        _pin(MAIL_URL, "send", "h2", perimeter_db.PIN_PENDING)
        with profile_context(gateway["op"]):
            result = await manage_tool_pins("history")
        assert sorted(result["backends"]) == ["forge", "mail"]
        assert result["backends"]["forge"]["pins"][0]["state"] == perimeter_db.PIN_APPROVED
        assert "held_total" not in result

    async def test_history_changes_nothing(self, gateway: dict[str, Profile]) -> None:
        _pin(FORGE_URL, "merge", "h1", perimeter_db.PIN_PENDING)
        with profile_context(gateway["op"]):
            before = await manage_tool_pins("list", "forge")
            await manage_tool_pins("history", "forge")
            await manage_tool_pins("history")
            after = await manage_tool_pins("list", "forge")
        assert before == after


class TestWhoMayAsk:
    @pytest.mark.parametrize("action", ["list", "history"])
    async def test_an_agent_is_refused_both_reads(
        self, gateway: dict[str, Profile], action: str
    ) -> None:
        _pin(FORGE_URL, "merge", "h1", perimeter_db.PIN_PENDING)
        with profile_context(gateway["ag"]):
            for backend in (None, "forge"):
                result = await manage_tool_pins(action, backend)
                assert "operator" in result["error"].lower()
                assert "merge" not in repr(result)

    @pytest.mark.parametrize("action", ["approve", "reject", "approve_all"])
    async def test_a_decision_always_needs_a_backend(
        self, gateway: dict[str, Profile], action: str
    ) -> None:
        _pin(FORGE_URL, "merge", "h1", perimeter_db.PIN_PENDING)
        with profile_context(gateway["op"]):
            result = await manage_tool_pins(action, None, "merge")
            still = await manage_tool_pins("list", "forge")
        assert "needs a backend" in result["error"]
        assert [h["tool"] for h in still["held"]] == ["merge"]
