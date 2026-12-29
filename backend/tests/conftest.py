"""Keep local database and Grafana credentials out of the unit test suite."""

from app.core.config import Settings, get_settings

# Apply before importing app.main during collection. Tests pass explicit settings.
Settings.model_config["env_file"] = None
get_settings.cache_clear()
