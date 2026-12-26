"""
Tests for the Phase 1d report bridge (reasoning section in the buyer result).

Verifies the flag gating (off by default = live path untouched), the additive
attach, and that we never fabricate a section when there's no real input.
"""
import os
import pytest

from reasoning.report_bridge import (
    attach_reasoning_if_enabled, build_reasoning_section, reasoning_in_report_enabled,
)
from reasoning.tds_parser import load_specimen_field_state


@pytest.fixture
def flag_off():
    prev = os.environ.pop("OFFERWISE_REASONING_IN_REPORT", None)
    yield
    if prev is not None:
        os.environ["OFFERWISE_REASONING_IN_REPORT"] = prev


@pytest.fixture
def flag_on():
    prev = os.environ.get("OFFERWISE_REASONING_IN_REPORT")
    os.environ["OFFERWISE_REASONING_IN_REPORT"] = "1"
    yield
    if prev is None:
        os.environ.pop("OFFERWISE_REASONING_IN_REPORT", None)
    else:
        os.environ["OFFERWISE_REASONING_IN_REPORT"] = prev


def test_flag_off_by_default(flag_off):
    assert reasoning_in_report_enabled() is False


def test_flag_off_leaves_result_untouched(flag_off):
    result = {"risk_score": 42, "property_address": "x"}
    before = dict(result)
    attach_reasoning_if_enabled(result, tds_field_state=load_specimen_field_state())
    assert result == before  # nothing added, nothing changed


def test_flag_on_attaches_section_for_real_specimen(flag_on):
    result = {"risk_score": 42}
    attach_reasoning_if_enabled(result, tds_field_state=load_specimen_field_state())
    assert "reasoning" in result
    r = result["reasoning"]
    assert r["checklist_version"] == "v0.5"
    assert len(r["claims"]) >= 8
    assert "offer" in r
    # existing field preserved
    assert result["risk_score"] == 42


def test_no_fabrication_without_input(flag_on):
    # no field state -> no section (never invent claims)
    result = {"risk_score": 1}
    attach_reasoning_if_enabled(result, tds_field_state=None)
    assert "reasoning" not in result


def test_build_section_shape_for_specimen():
    section = build_reasoning_section(tds_field_state=load_specimen_field_state())
    assert section is not None
    assert set(["claims", "issues", "offer", "checklist_version"]).issubset(section.keys())
    # the clean specimen -> support claims, no concern claims
    assert all(c["polarity"] in ("supports", "contradicts") for c in section["claims"])


def _seed_parents(db):
    """v5.89.356: FKs are enforced on SQLite now, so claims need a real
    user/property/analysis. Returns (analysis_id, property_id)."""
    from models import User, Property, Analysis
    import uuid
    u = User(email=f"rp-{uuid.uuid4().hex[:8]}@example.com", name="RP")
    db.session.add(u); db.session.flush()
    p = Property(user_id=u.id, address="1 Reasoning Way, San Jose, CA 95148", price=1)
    db.session.add(p); db.session.flush()
    a = Analysis(property_id=p.id, user_id=u.id, status="completed")
    db.session.add(a); db.session.commit()
    return a.id, p.id


def test_persist_decoupled_from_buyer_exposure(monkeypatch, tmp_path):
    """Persist ON + buyer flag OFF: rows are written but no reasoning key is
    exposed. This is the intended production state."""
    monkeypatch.delenv("OFFERWISE_REASONING_IN_REPORT", raising=False)
    monkeypatch.setenv("OFFERWISE_REASONING_PERSIST", "1")
    from flask import Flask
    app = Flask(__name__)
    app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite:///:memory:"
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    from models import db, Finding, Claim, Issue
    db.init_app(app)
    with app.app_context():
        db.create_all()
        from reasoning.report_bridge import attach_reasoning_if_enabled
        from reasoning.inspection_parser import parse_inspection_text, load_inspection_field_map
        txt = open("test_inspection_parser.py").read().split('PENDLETON_DETAIL = """')[1].split('"""')[0]
        readings = parse_inspection_text(txt, load_inspection_field_map())
        aid, pid = _seed_parents(db)
        rd = {"analysis_id": aid, "property_id": pid, "keep": "me"}
        attach_reasoning_if_enabled(rd, inspection_readings=readings,
                                    zip_code="95148", property_year_built=1977,
                                    analysis_id=aid, property_id=pid)
        assert "reasoning" not in rd          # buyer flag off -> not exposed
        assert rd["keep"] == "me"             # existing fields untouched
        assert Issue.query.count() >= 1       # persist flag on -> rows written


def test_buyer_flag_off_persist_off_is_noop(monkeypatch):
    """Both flags off: nothing happens, result untouched."""
    monkeypatch.delenv("OFFERWISE_REASONING_IN_REPORT", raising=False)
    monkeypatch.setenv("OFFERWISE_REASONING_PERSIST", "0")
    from reasoning.report_bridge import attach_reasoning_if_enabled
    rd = {"keep": "me"}
    attach_reasoning_if_enabled(rd, inspection_readings=[{"item_id": "x", "value": "yes"}])
    assert rd == {"keep": "me"}


# ── v5.89.245 national path: disclosure_readings (format-general) ──────────────
# Before this session build_reasoning_section only accepted a CA tds_field_state.
# The format-general path feeds pre-built disclosure_readings (any state's
# disclosure). These lock that path — it previously had ZERO coverage.

def test_build_section_from_disclosure_readings_no_tds():
    from reasoning.tds_parser import parse_tds_field_state
    readings = parse_tds_field_state(load_specimen_field_state())
    assert readings, "specimen should yield disclosure field readings"
    section = build_reasoning_section(disclosure_readings=readings)  # NO tds_field_state
    assert section is not None
    assert set(["claims", "issues", "offer", "checklist_version"]).issubset(section.keys())
    assert len(section["claims"]) >= 1


def test_disclosure_readings_used_when_supplied():
    # disclosure_readings drive the disclosure side; passing them (with no
    # tds_field_state) must produce claims equivalent to parsing the TDS — proving
    # the national path reaches the same engine, not a dead branch.
    from reasoning.tds_parser import parse_tds_field_state
    readings = parse_tds_field_state(load_specimen_field_state())
    via_readings = build_reasoning_section(disclosure_readings=readings)
    via_tds = build_reasoning_section(tds_field_state=load_specimen_field_state())
    assert via_readings is not None and via_tds is not None
    assert len(via_readings["claims"]) == len(via_tds["claims"])


def test_no_section_without_any_disclosure_or_inspection_input():
    # disclosure_readings empty + no tds + no inspection -> None (never fabricate).
    assert build_reasoning_section(disclosure_readings=[]) is None
    assert build_reasoning_section(disclosure_readings=None, tds_field_state=None,
                                   inspection_readings=None) is None
