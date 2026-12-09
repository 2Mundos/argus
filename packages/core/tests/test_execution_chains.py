"""Complete alternatives and per-difficulty inheritance, without runtime side effects."""

from copy import deepcopy

import pytest
from argus_core.execution_chains import (
    EXECUTION_CAPABILITIES,
    WORKER_EXECUTION_CAPABILITIES,
    ExecutionChains,
    capability_key,
    copilot_warnings,
    is_execution_capability,
    required_capabilities,
    resolve_chains,
)
from pydantic import ValidationError

LEVELS = ("trivial", "simple", "standard", "hard")


def single(id="direct", provider="local", adapter="claude", model=None):
    return {
        "id": id,
        "mode": "single",
        "runtime": "nanoclaw",
        "harness": {
            "adapter": adapter,
            "provider": provider,
            "account_id": "account-one",
            "model": model or {"source": "account"},
        },
    }


def paired():
    return {
        **single("pair"),
        "mode": "paired",
        "executor": {
            "adapter": "opencode",
            "provider": "custom",
            "account_id": "account-two",
            "model": {"source": "explicit", "id": "vendor/code"},
        },
    }


def policy(level, alternatives):
    return ExecutionChains.model_validate(
        {"version": 1, "difficulties": {level: alternatives}}
    )


@pytest.mark.parametrize("difficulty", LEVELS)
@pytest.mark.parametrize("reverse", [False, True])
def test_mixed_complete_alternatives_roundtrip(difficulty, reverse):
    entries = [paired(), single()]
    if reverse:
        entries.reverse()
    value = {"version": 1, "difficulties": {difficulty: entries}}
    parsed = ExecutionChains.model_validate(value)
    assert parsed.model_dump(mode="json") == value
    assert ExecutionChains.model_validate_json(parsed.model_dump_json()) == parsed
    direct = next(a for a in parsed.difficulties[difficulty] if a.mode == "single")
    assert "executor" not in direct.model_dump(mode="json")


@pytest.mark.parametrize(
    "change",
    [
        {"executor": None},
        {"executor": paired()["executor"]},
        {"runtime": "builtin"},
        {"mode": "agent"},
        {"extra": True},
        {"id": " route "},
        {"harness": {**single()["harness"], "adapter": "opencode"}},
        {"harness": {**single()["harness"], "provider": "cursor"}},
        {"harness": {**single()["harness"], "account_id": ""}},
        {"harness": {**single()["harness"], "url": "https://example.invalid"}},
        {
            "harness": {
                **single()["harness"],
                "model": {"source": "explicit", "id": "other"},
            }
        },
    ],
)
def test_reject_unsupported_or_open_contract(change):
    with pytest.raises(ValidationError):
        policy("hard", [{**single(), **change}])


@pytest.mark.parametrize(
    "entries", [[], [single(), single()], [single(str(n)) for n in range(17)]]
)
def test_chain_bounds_and_unique_ids(entries):
    with pytest.raises(ValidationError):
        policy("simple", entries)


def test_sixteen_distinct_routes_and_same_id_in_other_difficulty():
    entries = [single(str(n)) for n in range(16)]
    assert len(policy("simple", entries).difficulties["simple"]) == 16
    assert (
        len(
            ExecutionChains.model_validate(
                {
                    "version": 1,
                    "difficulties": {"trivial": [single()], "hard": [single()]},
                }
            ).difficulties
        )
        == 2
    )


@pytest.mark.parametrize(
    "value",
    [
        {"version": 2, "difficulties": {}},
        {"version": 1, "difficulties": {"unknown": [single()]}},
        {"version": 1, "difficulties": {}, "fallback": []},
    ],
)
def test_policy_is_closed_and_versioned(value):
    with pytest.raises(ValidationError):
        ExecutionChains.model_validate(value)


@pytest.mark.parametrize(
    "provider,adapter", [("anthropic", "claude"), ("openai", "codex")]
)
def test_native_single_requires_explicit_model(provider, adapter):
    route = single(provider=provider, adapter=adapter)
    with pytest.raises(ValidationError, match="unsupported_harness_selector"):
        policy("standard", [route])
    route["harness"]["model"] = {"source": "explicit", "id": "vendor/model-1"}
    assert (
        policy("standard", [route]).difficulties["standard"][0].harness.provider
        == provider
    )


@pytest.mark.parametrize("model", ["", " /invalid", "x" * 201, "model?key=value"])
def test_model_ids_are_not_repaired(model):
    route = single(provider="anthropic", model={"source": "explicit", "id": model})
    with pytest.raises(ValidationError):
        policy("standard", [route])


def test_local_redirect_guard_and_executor_only_adapters():
    route = paired()
    route["executor"].update(adapter="claude", provider="anthropic")
    with pytest.raises(ValidationError, match="local_pair_restriction"):
        policy("trivial", [route])
    for adapter, provider in [
        ("opencode", "custom"),
        ("dsh", "custom"),
        ("dsh", "local"),
        ("agent", "cursor"),
        ("copilot", "copilot"),
    ]:
        route = single(adapter=adapter, provider=provider)
        with pytest.raises(ValidationError, match="unsupported_harness_selector"):
            policy("hard", [route])
    # A local harness may pair with dsh (custom or local) just like opencode.
    for provider, account_id, model in [
        ("local", "account-one", {"source": "account"}),
        ("custom", "account-two", {"source": "account"}),
        ("custom", "account-two", {"source": "explicit", "id": "vendor/code"}),
    ]:
        ok = paired()
        ok["executor"].update(
            adapter="dsh", provider=provider, account_id=account_id, model=model
        )
        assert (
            policy("trivial", [ok]).difficulties["trivial"][0].executor.adapter == "dsh"
        )
    # dsh rejects unsupported providers (no DeepSeek-native provider) and explicit local model.
    for provider, model in [
        ("anthropic", {"source": "explicit", "id": "vendor/code"}),
        ("openai", {"source": "explicit", "id": "vendor/code"}),
        ("local", {"source": "explicit", "id": "vendor/code"}),
    ]:
        bad = paired()
        bad["harness"]["provider"] = "custom"
        bad["executor"].update(adapter="dsh", provider=provider, model=model)
        with pytest.raises(ValidationError, match="unsupported_executor_selector"):
            policy("hard", [bad])


def test_custom_harness_does_not_inherit_local_only_pair_restrictions():
    route = paired()
    route["harness"]["provider"] = "custom"
    route["executor"].update(adapter="claude", provider="anthropic")
    assert policy("hard", [route]).difficulties["hard"][0].executor.adapter == "claude"


def test_pair_requires_executor_and_valid_role_provider():
    route = single()
    route["mode"] = "paired"
    with pytest.raises(ValidationError):
        policy("simple", [route])
    route["executor"] = {**paired()["executor"], "provider": "anthropic"}
    with pytest.raises(ValidationError, match="unsupported_executor_selector"):
        policy("simple", [route])


def test_same_native_provider_cannot_select_two_accounts_for_one_gateway_lane():
    route = single(provider="anthropic", model={"source": "explicit", "id": "harness"})
    route.update(
        mode="paired", executor={**route["harness"], "account_id": "different"}
    )
    with pytest.raises(ValidationError, match="one_gateway_account_per_provider"):
        policy("standard", [route])
    route["executor"]["account_id"] = route["harness"]["account_id"]
    assert policy("standard", [route]).difficulties["standard"][0].mode == "paired"


def test_account_is_an_optional_pin_and_unpinned_roundtrips_without_it():
    route = single()
    del route["harness"]["account_id"]
    value = {"version": 1, "difficulties": {"trivial": [route]}}
    parsed = ExecutionChains.model_validate(value)
    assert parsed.difficulties["trivial"][0].harness.account_id is None
    assert parsed.model_dump(mode="json") == value
    explicit_null = deepcopy(value)
    explicit_null["difficulties"]["trivial"][0]["harness"]["account_id"] = None
    assert ExecutionChains.model_validate(explicit_null) == parsed
    pinned = policy("trivial", [single()])
    assert (
        resolve_chains(parsed)["trivial"].revision
        != resolve_chains(pinned)["trivial"].revision
    )


def test_unpinned_native_pair_defers_the_same_account_rule_to_selection():
    route = single(provider="anthropic", model={"source": "explicit", "id": "harness"})
    route.update(mode="paired", executor={**route["harness"]})
    del route["executor"]["account_id"]
    assert policy("standard", [route]).difficulties["standard"][0].mode == "paired"
    del route["harness"]["account_id"]
    assert policy("standard", [route]).difficulties["standard"][0].mode == "paired"


@pytest.mark.parametrize(
    "adapter,provider,source",
    [
        ("claude", "anthropic", "explicit"),
        ("codex", "openai", "explicit"),
        ("agent", "cursor", "explicit"),
        ("copilot", "copilot", "explicit"),
        ("opencode", "local", "account"),
        ("opencode", "custom", "account"),
        ("opencode", "custom", "explicit"),
        ("dsh", "local", "account"),
        ("dsh", "custom", "account"),
        ("dsh", "custom", "explicit"),
    ],
)
def test_executor_selector_matrix_is_independent_of_harness_model(
    adapter, provider, source
):
    route = single(provider="custom")
    route["mode"] = "paired"
    route["executor"] = {
        "adapter": adapter,
        "provider": provider,
        "account_id": "account-two",
        "model": {
            "source": source,
            **({"id": "vendor/code"} if source == "explicit" else {}),
        },
    }
    parsed = policy("hard", [route]).difficulties["hard"][0]
    assert parsed.model_dump(mode="json") == route


def test_custom_same_account_selectors_still_preserve_both_roles():
    route = paired()
    route["harness"]["provider"] = "custom"
    route["executor"]["account_id"] = route["harness"]["account_id"]
    parsed = policy("hard", [route]).difficulties["hard"][0]
    assert parsed.harness.account_id == parsed.executor.account_id
    assert parsed.harness.model.source == "account"
    assert parsed.executor.model.source == "explicit"


@pytest.mark.parametrize("difficulty", LEVELS)
def test_project_replaces_whole_chain_and_reset_inherits(difficulty):
    global_policy = policy(difficulty, [paired(), single()])
    project_policy = policy(difficulty, [single("override")])
    result = resolve_chains(global_policy, project_policy)
    assert result[difficulty].source == "project"
    assert [a.id for a in result[difficulty].alternatives] == ["override"]
    inherited = resolve_chains(global_policy, ExecutionChains())
    assert inherited[difficulty].source == "global"
    assert [a.id for a in inherited[difficulty].alternatives] == ["pair", "direct"]
    assert inherited[difficulty] == resolve_chains(global_policy)[difficulty]
    assert all(result[d].source == "legacy" for d in LEVELS if d != difficulty)


def test_legacy_has_no_implicit_routes_and_inheritance_does_not_mutate_inputs():
    assert all(
        r.source == "legacy" and r.alternatives is None
        for r in resolve_chains().values()
    )
    global_policy = policy("trivial", [single()])
    before = deepcopy(global_policy)
    result = resolve_chains(global_policy, policy("hard", [paired()]))
    result["trivial"].alternatives[0].id = "changed"
    assert global_policy == before
    assert resolve_chains(global_policy)["trivial"].alternatives[0].id == "direct"


def test_revision_is_deterministic_per_difficulty_and_tracks_order_and_source():
    base = policy("hard", [paired(), single()])
    route = resolve_chains(base)["hard"]
    assert (
        resolve_chains(ExecutionChains.model_validate_json(base.model_dump_json()))[
            "hard"
        ]
        == route
    )
    unrelated = base.model_copy(deep=True)
    unrelated.difficulties["simple"] = policy("simple", [single()]).difficulties[
        "simple"
    ]
    assert resolve_chains(unrelated)["hard"].revision == route.revision
    reordered = policy("hard", [single(), paired()])
    assert resolve_chains(reordered)["hard"].revision != route.revision
    assert resolve_chains(base, base)["hard"].revision != route.revision


def native_pair(harness_effort=None, executor_effort=None, executor="codex"):
    provider = {"codex": "openai", "claude": "anthropic", "copilot": "copilot"}
    route = {
        "id": "native",
        "mode": "paired",
        "runtime": "nanoclaw",
        "harness": {
            "adapter": "claude",
            "provider": "anthropic",
            "model": {"source": "explicit", "id": "claude-opus-4-7"},
        },
        "executor": {
            "adapter": executor,
            "provider": provider[executor],
            "model": {"source": "explicit", "id": "gpt-5.5"},
        },
    }
    if harness_effort:
        route["harness"]["effort"] = harness_effort
    if executor_effort:
        route["executor"]["effort"] = executor_effort
    return route


@pytest.mark.parametrize("difficulty", LEVELS)
def test_effort_is_per_role_roundtrips_and_omission_keeps_revision(difficulty):
    plain = policy(difficulty, [native_pair()])
    assert "effort" not in plain.model_dump_json()
    value = {
        "version": 1,
        "difficulties": {difficulty: [native_pair("max", "low"), single()]},
    }
    parsed = ExecutionChains.model_validate(value)
    assert parsed.model_dump(mode="json") == value
    pair = parsed.difficulties[difficulty][0]
    assert (pair.harness.effort, pair.executor.effort) == ("max", "low")
    # Setting, changing or clearing one role's effort changes only that level.
    revisions = {
        resolve_chains(policy(difficulty, [native_pair(*efforts)]))[difficulty].revision
        for efforts in [(None, None), ("max", None), ("high", None), (None, "low")]
    }
    assert len(revisions) == 4
    assert (
        resolve_chains(policy(difficulty, [native_pair()]))[difficulty]
        == resolve_chains(plain)[difficulty]
    )
    # A project without the level inherits the global effort; one with it replaces.
    inherited = resolve_chains(parsed, ExecutionChains())[difficulty]
    assert inherited.source == "global"
    assert inherited.alternatives[0].executor.effort == "low"
    own = resolve_chains(parsed, policy(difficulty, [native_pair(None, "high")]))
    assert own[difficulty].alternatives[0].executor.effort == "high"
    assert own[difficulty].alternatives[0].harness.effort is None


@pytest.mark.parametrize(
    "role,effort,model,reason",
    [
        ("harness", "ultra", None, "harness_effort_invalid"),
        ("harness", "High", None, "should match pattern"),
        ("executor", "max", None, "executor_effort_unsupported_by_model"),
        ("executor", "minimal", None, "executor_effort_invalid"),
        ("harness", "low", "claude-sonnet-4-5-20250929", "unsupported_by_model"),
        ("harness", "xhigh", "claude-opus-4-6", "unsupported_by_model"),
        ("harness", "high", "claude-3-7-sonnet-latest", "unsupported_by_model"),
    ],
)
def test_effort_rejects_invalid_levels_and_model_restrictions(
    role, effort, model, reason
):
    route = native_pair()
    route[role]["effort"] = effort
    if model:
        route[role]["model"]["id"] = model
    with pytest.raises(ValidationError, match=reason):
        policy("hard", [route])


@pytest.mark.parametrize(
    "role,adapter,provider",
    [
        ("harness", "claude", "local"),
        ("harness", "claude", "custom"),
        ("executor", "opencode", "custom"),
        ("executor", "dsh", "custom"),
        ("executor", "dsh", "local"),
        ("executor", "agent", "cursor"),
    ],
)
def test_effort_on_adapter_without_interface_is_rejected_not_ignored(
    role, adapter, provider
):
    route = paired()
    route["harness"]["provider"] = "custom"
    route[role].update(adapter=adapter, provider=provider, effort="high")
    if adapter == "agent":
        route[role]["model"] = {"source": "explicit", "id": "vendor/code"}
    elif provider == "local":
        route[role]["model"] = {"source": "account"}
    with pytest.raises(ValidationError, match=f"{role}_effort_unsupported:"):
        policy("hard", [route])
    del route[role]["effort"]
    assert policy("hard", [route])


def test_model_rules_allow_supported_levels_and_unlisted_models():
    route = native_pair("high", "none", executor="copilot")
    assert policy("hard", [route]).difficulties["hard"][0].executor.effort == "none"
    for role, effort, model in [
        ("harness", "max", "claude-opus-4-6"),
        ("harness", "high", "claude-opus-4-5-20251101"),
        ("harness", "max", "claude-future-model"),
        ("executor", "ultra", "gpt-6-sol"),
        ("executor", "ultra", "vendor-unlisted"),
    ]:
        route = native_pair()
        route[role].update(effort=effort, model={"source": "explicit", "id": model})
        assert getattr(policy("hard", [route]).difficulties["hard"][0], role).effort


def test_capabilities_publish_effort_support_per_role():
    caps = {c.id: c for c in EXECUTION_CAPABILITIES}
    assert caps["nanoclaw:harness:claude:anthropic"].efforts[-1] == "max"
    assert caps["nanoclaw:harness:codex:openai"].efforts == [
        "low",
        "medium",
        "high",
        "xhigh",
    ]
    assert caps["nanoclaw:executor:codex:openai"].effort_unlisted_models == "unverified"
    assert (
        "--reasoning-effort"
        in caps["nanoclaw:executor:copilot:copilot"].effort_interface
    )
    assert (
        caps["nanoclaw:executor:agy:google"].effort_interface == "agy --effort <level>"
    )
    assert caps["nanoclaw:executor:agy:google"].efforts == [
        "low",
        "medium",
        "high",
        "xhigh",
        "max",
    ]
    assert "thought_level" in caps["nanoclaw:harness:agy:google"].effort_interface
    assert caps["nanoclaw:harness:agy:google"].efforts == [
        "low",
        "medium",
        "high",
        "xhigh",
        "max",
    ]
    assert caps["nanoclaw:harness:agy:google"].modes == ["single", "paired"]
    agy_single = policy(
        "standard",
        [
            {
                "id": "agy-direct",
                "mode": "single",
                "runtime": "nanoclaw",
                "harness": {
                    "adapter": "agy",
                    "provider": "google",
                    "model": {"source": "explicit", "id": "gemini-4-neon"},
                    "effort": "xhigh",
                },
            }
        ],
    )
    assert agy_single.difficulties["standard"][0].harness.effort == "xhigh"
    for id in [
        "nanoclaw:harness:claude:local",
        "nanoclaw:harness:claude:custom",
        "nanoclaw:executor:agent:cursor",
        "nanoclaw:executor:opencode:local",
        "nanoclaw:executor:opencode:custom",
        "nanoclaw:executor:dsh:local",
        "nanoclaw:executor:dsh:custom",
    ]:
        assert caps[id].efforts == [] and caps[id].effort_interface is None


def test_worker_runtime_chains_need_worker_capabilities_and_nanoclaw_is_unchanged():
    legacy = single()
    native = {**single("native"), "runtime": "worker"}
    chains = ExecutionChains.model_validate(
        {"version": 1, "difficulties": {"standard": [native, legacy]}}
    )
    native_alt, legacy_alt = chains.difficulties["standard"]
    assert native_alt.runtime == "worker" and legacy_alt.runtime == "nanoclaw"
    assert required_capabilities(native_alt) == {
        "execution-chains-v1",
        "worker:harness:claude:local",
    }
    assert required_capabilities(legacy_alt) == {
        "execution-chains-v1",
        "nanoclaw:harness:claude:local",
    }
    assert ExecutionChains.model_validate(chains.model_dump()) == chains
    with pytest.raises(ValidationError):
        ExecutionChains.model_validate(
            {
                "version": 1,
                "difficulties": {"standard": [{**single(), "runtime": "docker"}]},
            }
        )


def test_both_capability_families_resolve_and_old_ids_keep_their_names():
    assert is_execution_capability("nanoclaw:harness:claude:local")
    assert is_execution_capability("worker:harness:claude:local")
    assert not is_execution_capability("python")
    assert capability_key("nanoclaw:executor:dsh:custom") == "executor:dsh:custom"
    assert capability_key("worker:executor:dsh:custom") == "executor:dsh:custom"
    assert next(c.id for c in EXECUTION_CAPABILITIES).startswith("nanoclaw:")
    assert [capability_key(c.id) for c in EXECUTION_CAPABILITIES] == [
        capability_key(c.id) for c in WORKER_EXECUTION_CAPABILITIES
    ]


def test_copilot_warnings_name_each_entry_and_ignore_other_providers():
    copilot = {"adapter": "copilot", "provider": "copilot", "account_id": "a"}
    levels = {
        "hard": [single("plain"), {**paired(), "id": "cp", "executor": copilot}],
        "simple": [{**single("solo"), "harness": copilot}],
    }
    assert copilot_warnings(levels) == [
        "difficulties/hard/cp/executor: copilot ends with NanoClaw (Phase 6)",
        "difficulties/simple/solo/harness: copilot ends with NanoClaw (Phase 6)",
    ]
    assert copilot_warnings({"hard": [paired()]}) == []
