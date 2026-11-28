"""Errors raised by the static documentation renderer."""

from __future__ import annotations


class SiteRenderError(ValueError):
    """Raised when a site model cannot be rendered into safe artifacts."""


__all__ = ["SiteRenderError"]
