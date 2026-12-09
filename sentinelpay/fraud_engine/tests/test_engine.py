from datetime import datetime
from decimal import Decimal

from fraud_engine.engine import PaymentContext, decide, evaluate

BASE = dict(
    amount=Decimal("500.00"),
    source_account_avg_amount_30d=Decimal("600.00"),
    payments_last_hour=1,
    failed_attempts_last_hour=0,
    beneficiary_added_at=None,
    payment_time=datetime(2026, 10, 17, 14, 0),
    is_new_device=False,
    ip_country="IN",
    home_country="IN",
)


def ctx(**overrides):
    return PaymentContext(**{**BASE, **overrides})


def test_normal_payment_is_approved():
    result = evaluate(ctx())
    assert result.score == 0
    assert result.decision == "APPROVE"
    assert len(result.results) == 8


def test_high_amount_scores_30():
    result = evaluate(ctx(amount=Decimal("150000.00")))
    assert "R-01" in [r.rule_id for r in result.triggered_rules]
    assert result.score >= 30


def test_velocity_rule_triggers_at_hourly_limit():
    below_limit = evaluate(ctx(payments_last_hour=4))
    at_limit = evaluate(ctx(payments_last_hour=5))

    assert "R-03" not in [r.rule_id for r in below_limit.triggered_rules]
    assert "R-03" in [r.rule_id for r in at_limit.triggered_rules]
    assert at_limit.score == 15


def test_decision_boundaries():
    assert decide(29)[0] == "APPROVE"
    assert decide(30)[0] == "STEP_UP"
    assert decide(49)[0] == "STEP_UP"
    assert decide(50)[0] == "REVIEW"
    assert decide(79)[0] == "REVIEW"
    assert decide(80)[0] == "DECLINE"


def test_risk_categories_use_the_presentation_bands():
    assert decide(0)[1] == "LOW"
    assert decide(29)[1] == "LOW"
    assert decide(30)[1] == "MEDIUM"
    assert decide(59)[1] == "MEDIUM"
    assert decide(60)[1] == "HIGH"
    assert decide(79)[1] == "HIGH"
    assert decide(80)[1] == "CRITICAL"
    assert decide(100)[1] == "CRITICAL"


def test_score_is_capped_at_100():
    risky = ctx(
        amount=Decimal("900000.00"),
        payments_last_hour=20,
        failed_attempts_last_hour=10,
        beneficiary_added_at=datetime(2026, 10, 17, 13, 0),
        payment_time=datetime(2026, 10, 17, 2, 0),
        is_new_device=True,
        ip_country="RU",
    )
    assert evaluate(risky).score == 100


def test_night_window_is_inclusive_of_04_and_exclusive_of_05():
    at_04 = evaluate(ctx(payment_time=datetime(2026, 10, 17, 4, 59)))
    at_05 = evaluate(ctx(payment_time=datetime(2026, 10, 17, 5, 0)))

    assert "R-06" in [r.rule_id for r in at_04.triggered_rules]
    assert "R-06" not in [r.rule_id for r in at_05.triggered_rules]
    assert "outside" in next(r.explanation for r in at_05.results if r.rule_id == "R-06")


def test_missing_device_and_ip_signals_are_not_counted_as_clear():
    result = evaluate(ctx(is_new_device=None, ip_country=None, home_country=None))
    rules = {rule.rule_id: rule for rule in result.results}

    assert rules["R-07"].evaluated is False
    assert rules["R-08"].evaluated is False
    assert rules["R-07"].points == rules["R-08"].points == 0


def test_untriggered_rule_explanations_describe_clear_results():
    result = evaluate(ctx())
    rules = {rule.rule_id: rule for rule in result.results}

    assert "below the high-amount limit" in rules["R-01"].explanation
    assert "0.8x" in rules["R-02"].explanation
    assert "outside the unusual-hours window" in rules["R-06"].explanation
    assert "matches home country" in rules["R-08"].explanation


def test_every_triggered_rule_has_explanation():
    for r in evaluate(ctx(failed_attempts_last_hour=4)).triggered_rules:
        assert r.explanation
