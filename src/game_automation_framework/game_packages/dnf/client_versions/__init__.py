"""Resolve local Python counterparts to the negotiated native drivers."""

import re
from dataclasses import replace
from importlib import import_module
from pkgutil import iter_modules

from game_automation_framework.contracts import ApiFault
from game_automation_framework.ports import ClientVersion
from ..state import driver_state_profile

_BUILTIN_ALIASES = {"mock": "fixture", "mock-alt": "fixture_alt"}


def version_module(driver: str):
    if not isinstance(driver, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", driver):
        raise ApiFault("VERSION_MISMATCH", "Driver has an invalid adapter identifier")
    name = _BUILTIN_ALIASES.get(driver, driver.replace("-", "_"))
    module = f"{__name__}.{name}"
    try:
        return import_module(module)
    except ModuleNotFoundError as error:
        if error.name != module:
            raise
        raise ApiFault("UNSUPPORTED_CAPABILITY", "No version adapter is installed for this driver",
                       {"driver": driver}) from error


def create_version(config: dict, info: dict) -> ClientVersion:
    driver = info.get("driver")
    if driver != config.get("expected_driver"):
        raise ApiFault("VERSION_MISMATCH", "Driver does not match the configured version adapter")
    if info.get("build") != config.get("expected_build", info.get("build")):
        raise ApiFault("VERSION_MISMATCH", "Driver build does not match the target configuration")
    module = version_module(driver)
    if getattr(module, "FACTORY_VERSION", 1) != 1:
        raise ApiFault("VERSION_MISMATCH", "The installed version adapter uses a different factory contract")
    session = module.create(config, info)
    if not isinstance(session, ClientVersion):
        raise ApiFault("VERSION_MISMATCH", "The installed version adapter did not create a compatible session")
    if config.get("xui_source"):
        from ....xui.plugin import definition_source

        session = replace(session, xui_definition_source=definition_source)
    return replace(session, **driver_state_profile(info, session))


def register_version_scenarios(registry, drivers):
    if drivers is None:
        drivers = (item.name for item in iter_modules(__path__))
    for driver in sorted(set(drivers)):
        try:
            module = version_module(driver)
        except ApiFault:
            # Discovery reports an unavailable adapter on this endpoint.
            # Other configured clients can still use their own adapters.
            continue
        register = getattr(module, "register", None)
        if register is not None:
            register(registry)


# Compatibility for single-version machine files created before registration.
LEGACY_DEVELOPMENT_VERSION = "S9A5"
