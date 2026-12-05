"""Report renderers: terminal text, Markdown (pull request comment), JSON; SARIF and HTML are Team features (``lockcast.team``)."""
from .text import render_text
from .markdown import render_markdown
from .jsonout import render_json


def _team_renderer(module: str, func: str):
    """SARIF and HTML live in ``lockcast.team`` (commercial license); they are imported only when asked for."""
    def render(report):
        import importlib
        return getattr(importlib.import_module(f"lockcast.team.{module}"), func)(report)
    render.__name__ = func
    return render


render_sarif = _team_renderer("sarif", "render_sarif")
render_html = _team_renderer("html", "render_html")

RENDERERS = {
    "text": render_text,
    "markdown": render_markdown,
    "md": render_markdown,
    "json": render_json,
    "sarif": render_sarif,
    "html": render_html,
}
