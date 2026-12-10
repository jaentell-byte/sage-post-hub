# Sage Post Hub

Your own social media scheduler.

- **Hub app** (`index.html`): served free by GitHub Pages. Schedule reels, photos and carousels, see the week, track results.
- **Robot** (`.github/workflows/publish.yml` + `publisher/publish.py`): runs every 15 minutes on GitHub and posts what's due to Facebook Pages, Instagram and YouTube, then adds the first comment.
- **TikTok** goes through Buffer.

Data files: `queue.json` (posts, written by the Hub), `status.json` (results, written by the robot), `accounts.json` (account names only).
Tokens live only in GitHub Secrets (`ACCOUNTS`, `YT_*`), never in files.
