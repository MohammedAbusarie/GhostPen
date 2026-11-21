"""AESP agent-facing HTTP API package (SPEC-00 §11, API.md)."""

from __future__ import annotations

from aesp.api.app import create_app

__all__ = ["create_app"]
