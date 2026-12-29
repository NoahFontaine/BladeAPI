# BladeAPI

The backend of Blades, a rowing club app: sign-in, squads, workouts, and when everyone is busy.
FastAPI and MongoDB, with Firebase for sign-in and one-way sync from Google Calendar and Outlook.
`API_CONTRACT.md` describes every endpoint.

## Run it locally

`../dev/stack.sh start` starts everything with fake settings: MongoDB, a Firebase sign-in emulator, this API on
http://127.0.0.1:8010 (interactive docs at `/docs`) and the app on http://localhost:5173. `status` and `stop` do what they say.

## Tests

`uv run pytest`. They need the MongoDB from the local stack (or another one in `TEST_MONGO_URI`), use their own
temporary databases, and never contact Google, Microsoft or Firebase.

## Render

- Build command: `pip install -r requirements.txt`
- Start command: `uvicorn main:app --host 0.0.0.0 --port $PORT`
- Health check path: `/health`. `/ready` also checks the database, to see whether a deploy works.
- Settings: `.env.example` lists and explains all of them. The API refuses to start if one is missing or wrong, and the log says which.

After changing dependencies, run `uv export --no-hashes --no-dev -o requirements.txt`, because Render installs from that file.
