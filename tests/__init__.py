"""Offline fixtures select their runtime explicitly, independent of the operator's .env."""
import os

# Several tests import main, which otherwise loads live credentials before mocks are installed.
os.environ.update(PYTHON_DOTENV_DISABLED="1", DEEPSEEK_API_KEY="", OPENALEX_API_KEY="", RADAR_RUNTIME="harness")
