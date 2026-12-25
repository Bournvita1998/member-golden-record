from app.worklist import exclusions, priority_key


def fields(tier=2, gaps=("CBP",), last="2026-11-01T00:00:00+00:00", outcome="voicemail", phone="(216) 555-0100"):
    return {"risk_tier": tier, "open_gaps": list(gaps), "last_contact_at": last,
            "last_contact_outcome": outcome, "phone": phone}


def order(**members):
    return sorted(members, key=lambda name: priority_key(members[name], name))


def test_risk_then_gaps_then_oldest_contact_then_id():
    assert order(
        e=fields(tier=None),
        d=fields(),
        c=fields(),
        older=fields(last="2026-09-01T00:00:00+00:00"),
        never=fields(last=None, outcome=None),
        two_gaps=fields(gaps=("CBP", "GSD")),
        tier4=fields(tier=4),
    ) == ["tier4", "two_gaps", "never", "older", "c", "d", "e"]


def test_wrong_number_goes_last_even_at_high_risk():
    assert order(a=fields(tier=4, outcome="wrong_number"), b=fields(tier=1)) == ["b", "a"]


def test_exclusions_explain_themselves():
    row = {"blocks": ["opted_out"], "group_blocks": [], "record": {"fields": fields(gaps=(), phone=None)}}
    assert exclusions(row) == ["opted_out", "no_open_gaps", "no_usable_phone"]
    assert exclusions({"blocks": [], "group_blocks": [], "record": {"fields": fields()}}) == []
