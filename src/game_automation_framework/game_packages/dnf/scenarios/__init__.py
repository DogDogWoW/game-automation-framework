"""Demand-driven game validation scenes."""


def chord_lead_confirmed(detail, expected_frames):
    lead = detail.get("leadFrames")
    if not isinstance(lead, dict):
        return False
    observed, second = lead.get("observed"), lead.get("secondAtFrame")
    return (lead.get("source") in {"native_keyboard_sample_consumed", "native_keyboard_previous_state"}
            and lead.get("requested") == expected_frames
            and type(observed) is int and observed >= expected_frames and type(second) is int and second > observed)
