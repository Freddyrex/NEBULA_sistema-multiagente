from types import SimpleNamespace

from nebula.frontend import smac_api
from nebula.frontend.smac_chat import _drop_contradictory_rejections


def test_chat_action_filter_rejects_adaptive_suggestions_at_round_zero(monkeypatch):
    monkeypatch.setattr(smac_api, "_rounds_completed_now", lambda *_: 0)
    monkeypatch.setattr(smac_api, "audit_event", lambda *args, **kwargs: None)
    deps = SimpleNamespace(log_dir=None, databases_dir=None)

    accepted, rejected = smac_api._filter_action_proposals(
        [
            {"kind": "select_aggregator", "params": {"algorithm": "Median"}},
            {"kind": "propose_architecture_change", "params": {
                "change": {"kind": "epochs", "epochs": 1}}},
        ],
        deps,
        "scenario-test",
    )

    assert accepted == []
    assert len(rejected) == 2
    assert all("rondas completadas" in reason for reason in rejected)


def test_same_trigger_is_not_shown_as_both_suggested_and_unnecessary():
    suggestions = [{"params": {"trigger": "straggler", "change": {"kind": "aggregator"}}}]
    rejected = [
        {"trigger": "straggler", "change": {"kind": "aggregator"}, "verdict": "no conviene"},
        {"trigger": "low_recall", "change": {"kind": "federation"}, "verdict": "no conviene"},
    ]

    assert _drop_contradictory_rejections(suggestions, rejected) == [rejected[1]]


def test_architecture_round_guard_rejects_an_expired_early_stop(monkeypatch):
    deps = SimpleNamespace(log_dir=None, databases_dir=None)
    monkeypatch.setattr(smac_api, "_rounds_completed_now", lambda *_: 10)

    ok, reason = smac_api._guard_architecture_change(
        deps, "scenario-test",
        {"change": {"kind": "rounds", "total_rounds": 8}},
    )

    assert not ok
    assert "propuesta caducada" in reason
    assert "ronda completada actual: r10" in reason
