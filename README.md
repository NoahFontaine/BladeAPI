# BladeAPI

FastAPI + MongoDB backend for the Blades app. `API_CONTRACT.md` describes every endpoint.

- Settings: see `.env.example`.
- Run: `uv run uvicorn main:app --reload`
- Test: `uv run pytest` (needs a MongoDB, by default `mongodb://127.0.0.1:27117`; set `TEST_MONGO_URI` to change it)
- On Render the start command is `uvicorn main:app --host 0.0.0.0 --port $PORT`
- After changing dependencies: `uv export --no-hashes --no-dev -o requirements.txt`
