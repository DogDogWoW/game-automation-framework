"""The wire contract is independent of the installed Driver release."""
import pytest

from game_automation_framework.adapters.driver import _check_protocol, _negotiated_info
from game_automation_framework.contracts import ApiFault


def test_negotiated_version_and_common_capabilities():
    session = dict(apiVersion=dict(major=1, minor=2, future=True), driverApiVersion=dict(major=1, minor=7),
                   capabilities=["state.read", "optional"])
    info = dict(api=dict(major=1, minor=7, extra="ok"), driverVersion="4.7.0",
                capabilities=["state.read", "new"])
    _check_protocol(session, info)
    shared = {"kind": "shared", "category": "ui"}
    session.update(eventKinds=["shared", "session_only"], eventCapabilities=[shared, {"kind": "session_only"}])
    info.update(eventKinds=["shared", "info_only"], eventCapabilities=[shared, {"kind": "info_only"}])
    negotiated = _negotiated_info(session, info)
    assert negotiated["capabilities"] == ["state.read"]
    assert negotiated["apiVersion"] == {"major": 1, "minor": 2}
    assert negotiated["eventKinds"] == ["shared"] and negotiated["eventCapabilities"] == [shared]
    with pytest.raises(ApiFault):
        _check_protocol(session, dict(info, api=dict(major=1, minor=6)))


@pytest.mark.parametrize("version", [None, {"major": 2, "minor": 0}, {"major": 1, "minor": 1},
                                     {"major": True, "minor": 2}])
def test_reject_invalid_or_unsupported_negotiation(version):
    native = dict(major=1, minor=1)
    with pytest.raises(ApiFault) as exc:
        _check_protocol(dict(apiVersion=version, driverApiVersion=native), {"api": native})
    assert exc.value.code == "VERSION_MISMATCH"
