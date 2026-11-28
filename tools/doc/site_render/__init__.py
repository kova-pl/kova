"""Deterministic static HTML documentation sites for Kovar."""

from .errors import SiteRenderError
from .renderer import (
    SEARCH_GLOBAL,
    SiteRenderer,
    escape_html,
    html_escape,
    load_site_model,
    render_module_page,
    render_model_from_document,
    render_package_page,
    render_root_page,
    render_search_index,
    render_site,
    render_site_bytes,
    render_site_from_json,
    render_site_from_mapping,
    safe_href,
    write_site,
    write_site_files,
)

__all__ = [
    "SEARCH_GLOBAL",
    "SiteRenderError",
    "SiteRenderer",
    "escape_html",
    "html_escape",
    "load_site_model",
    "render_module_page",
    "render_model_from_document",
    "render_package_page",
    "render_root_page",
    "render_search_index",
    "render_site",
    "render_site_bytes",
    "render_site_from_json",
    "render_site_from_mapping",
    "safe_href",
    "write_site",
    "write_site_files",
]
