"""Pure core logic: capability declarations, execution core, config storage.

This package must never import from ``snow_agent.cli`` or
``snow_agent.entrypoints`` so that future TUI / agent-loop front-ends can
reuse it directly.
"""
