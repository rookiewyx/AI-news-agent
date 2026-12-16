"""Paths in both the source checkout and the single-worker image."""
from pathlib import Path


APP_DIR = Path(__file__).resolve().parent
ROOT = APP_DIR.parent
WEB = ROOT / "web"
DATA = ROOT / "data"
DATASETS = ROOT / "eval" / "datasets"
RESULTS = ROOT / "eval" / "results"
MCP_SERVER = APP_DIR / "tools" / "radar_mcp.py"
