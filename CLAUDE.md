# Stream Recap Daily

Every morning this picks the most-watched Twitch clips from the last 24 hours, turns them into 9:16 vertical videos with subtitles, and schedules them on TikTok, YouTube Shorts and Instagram through Buffer.

## How it runs
- GitHub Actions: `.github/workflows/daily.yml` runs daily (~9:07 AM Central). It can also be run by hand from the Actions tab with "Test only" checked (makes clips, posts nothing).
- Other workflows: `batch.yml`, `transcript.yml`.
- Locally: Python, `pip install -r requirements.txt`, then `python run.py`.

## Main files
- `run.py` - main pipeline (fetch clips, edit, schedule posts).
- `speed_transcript.py` - transcript/subtitle helper.
- `config.json` - post times, clip count, preferred/blocked streamers.
- `requirements.txt` - Python dependencies.

## Rules
- Never open, print, edit or commit secrets: `.env` files, GitHub secrets, Twitch/Buffer API keys or tokens.
- Do not change posting settings (schedule/cron, post times, platforms, Buffer setup, `config.json` posting values) or anything that makes it post for real without asking Mason first.
- When testing, use dry run / "Test only" so nothing gets posted.
- Keep changes small and focused; explain what changed.
