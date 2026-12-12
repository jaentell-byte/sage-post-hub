# Sage Post Hub

Your own social media scheduler.

- **Hub app** (`index.html`): served free by GitHub Pages. Schedule reels, photos and carousels, see the week, track results.
- **Robot** (`.github/workflows/publish.yml` + `publisher/publish.py`): runs every 15 minutes on GitHub and posts what's due to Facebook Pages, Instagram, YouTube and Pinterest boards, then adds the first comment (Pinterest has no comments).
- **TikTok** goes through Buffer.

Data files: `queue.json` (posts, written by the Hub), `status.json` (results, written by the robot), `accounts.json` (account names only).
Tokens live only in GitHub Secrets (`ACCOUNTS`, `YT_*`, `PIN_*`). Pinterest replaces its sign-in token on every refresh, so the current one is kept in `pinterest.enc`, encrypted with the `PIN_KEY` secret; only the robot can read it.

**Pinterest:** connect in the Hub's Accounts tab. `.github/workflows/pinterest-connect.yml` finishes the sign-in and lists your boards. In Test mode (Trial access) pins are visible only to you and video pins aren't possible; switch to Live once Pinterest grants Standard access.
