"""Entry point: `uvicorn main:app`."""

from dotenv import load_dotenv

from blades.app import create_app
from blades.config import Settings

load_dotenv()

app = create_app(Settings.from_env(), auto_sync=True)
