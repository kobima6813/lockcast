"""Report renderers: terminal text, Markdown (pull request comment), JSON, SARIF, HTML."""
from .text import render_text
from .markdown import render_markdown
from .jsonout import render_json
from .sarif import render_sarif
from .html import render_html

RENDERERS = {
    "text": render_text,
    "markdown": render_markdown,
    "md": render_markdown,
    "json": render_json,
    "sarif": render_sarif,
    "html": render_html,
}
