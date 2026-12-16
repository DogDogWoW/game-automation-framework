"""Explicit composition of the installed verification scenarios."""


def build_registry(drivers=None, *, packages=None):
    from .runtime import Registry

    if packages is None:
        from .game_packages import dnf

        packages = ((dnf, drivers),)

    registry = Registry()
    for package, package_drivers in packages:
        package.register(registry, package_drivers)
        registry.conditional_inputs.update(getattr(package, "CONDITIONAL_INPUTS", ()))
    registry.validate()
    return registry
