"""AuA helps agents inspect, operate and verify user interfaces."""

from __future__ import annotations

__version__ = "0.65.0"

# Display text only. Package, skill and plugin identifiers stay stable for existing installs.
DISPLAY_NAME = "AuA"
CHAT_NAME_INSTRUCTION = f"Call this tool {DISPLAY_NAME} in chat. Never expand its name."

__all__ = ["__version__"]
