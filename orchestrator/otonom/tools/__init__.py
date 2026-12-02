"""Araç kayıt defteri kurulumu."""

from __future__ import annotations

from ..config import Settings
from .base import Tool, ToolContext, ToolRegistry, ToolResult
from .browse import BrowseTool
from .crawl import CrawlTool
from .extract import ExtractTool
from .search import SearchTool

__all__ = [
    "BrowseTool",
    "CrawlTool",
    "ExtractTool",
    "SearchTool",
    "Tool",
    "ToolContext",
    "ToolRegistry",
    "ToolResult",
    "build_registry",
]


def build_registry(settings: Settings) -> ToolRegistry:
    """Yapılandırmaya göre araçları kurar; kapalı araçlar hiç kaydedilmez."""
    tools: list[Tool] = [SearchTool(), ExtractTool()]
    if settings.crawl4ai_mode != "off":
        tools.append(CrawlTool())
    if settings.browse_mode != "off":
        tools.append(BrowseTool())
    return ToolRegistry(tools)
