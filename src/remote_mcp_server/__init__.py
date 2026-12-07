"""Remote MCP expense tracker server package."""


def main() -> None:
    """Run the FastMCP expense tracker server."""
    from .main import main as _main

    _main()
