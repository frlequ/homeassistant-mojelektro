"""Import shim so pure tests run where Home Assistant is not installed.

CI installs Home Assistant before pytest, so this does nothing there.
"""

from __future__ import annotations

import sys
import types


def _install_homeassistant_stub() -> None:
    try:
        import homeassistant.core  # noqa: F401
        import homeassistant.config_entries  # noqa: F401
        import homeassistant.helpers.config_validation  # noqa: F401
        import homeassistant.helpers.entity_registry  # noqa: F401
        import homeassistant.helpers.event  # noqa: F401
    except ImportError:
        pass
    else:
        return

    def add(name: str) -> types.ModuleType:
        module = types.ModuleType(name)
        module.__path__ = []  # type: ignore[attr-defined]
        sys.modules[name] = module
        return module

    homeassistant = add("homeassistant")
    core = add("homeassistant.core")
    core.HomeAssistant = type("HomeAssistant", (), {})
    entries = add("homeassistant.config_entries")
    entries.ConfigEntry = type("ConfigEntry", (), {})
    helpers = add("homeassistant.helpers")
    event = add("homeassistant.helpers.event")
    event.async_track_time_interval = lambda *args, **kwargs: None
    registry = add("homeassistant.helpers.entity_registry")
    validation = add("homeassistant.helpers.config_validation")
    validation.config_entry_only_config_schema = lambda domain: domain
    homeassistant.core = core
    homeassistant.config_entries = entries
    homeassistant.helpers = helpers
    helpers.event = event
    helpers.entity_registry = registry
    helpers.config_validation = validation


_install_homeassistant_stub()
