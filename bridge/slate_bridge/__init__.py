"""Slate Bridge for Docker: reads calendars and contacts, and has the engine
write them into a Slate vault."""

import os

VERSION = os.environ.get("SLATE_BRIDGE_VERSION", "dev")
