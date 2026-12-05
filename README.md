# VOX Egypt Dune showtime watcher

Sends a push notification to your phone as soon as showtimes appear on VOX Cinemas Egypt for:

- Dune: Part One (Re-Release): `/movies/dune-part-one-re-release`
- Dune: Part Two (Re-Release): `/movies/dune-part-two-re-release`
- Dune: Part Three (Preview Screening): `/movies/dune-part-three-preview-screening`

It checks every 5 minutes on GitHub Actions (free) and notifies you through the **ntfy** app (free, no account). Telegram is optional.

## How it detects showtimes

Each movie page on egy.voxcinemas.com is rendered on the server. When sessions exist, the page has a
`<section id="showtimes">` with links like `https://egy.voxcinemas.com/booking/0047-276742`. When
there are none, neither is there. The page shows the first date that has sessions, so even a movie that
opens next week shows its sessions today. (Checked on the live site: the regular Dune: Part Three page
already lists its 17 Dec sessions.)

## Why it won't fail silently

- **Self-test on every run.** Before it trusts "no showtimes yet", it opens a movie that is showing
  right now and makes sure it can see that movie's sessions. If VOX changes its layout or blocks the
  checker, the self-test fails and you get told.
- **Real-page check.** A redirect, block page or error page counts as a failure, never as "no showtimes".
- **Trouble alert.** After 3 failed runs in a row (~15 min) you get a warning, repeated every 6 hours
  until it recovers, then a "back to normal" message.
- **Daily heartbeat** at about 10:00 Cairo time, so silence always means "nothing yet", not "broken".
- **New listings.** If VOX adds a different Dune page (say a separate IMAX listing), you get an alert
  and it's watched automatically.
- **Can't miss it.** The "showtimes are out" alert is sent at max priority on 3 runs in a row.
- If a notification itself can't be sent, the run fails and GitHub emails you.

## Setup (about 5 minutes)

1. **Phone:** install **ntfy** (Play Store / App Store). Tap **+** and subscribe to a topic with a long
   random name, e.g. `kareem-dune-7xq2m9vp4t`. Anyone who knows the name can read it, so make it unguessable.
2. **GitHub:** create a new **public** repository and upload everything in this folder, keeping the
   `.github/workflows/watch.yml` path. (Public = unlimited free Actions minutes. A private repo gets
   2,000 min/month and a 5-minute schedule uses about 8,600. Your secrets stay private either way.)
   Tip: Finder/Explorer may hide the `.github` folder. If it doesn't upload, use **Add file → Create new
   file**, type `.github/workflows/watch.yml` as the name, and paste the file's contents.
3. In the repo: **Settings → Secrets and variables → Actions → New repository secret**
   - Name `NTFY_TOPIC`, value = your topic name.
4. **Actions** tab → enable workflows if asked → **VOX showtime watcher** → **Run workflow**.
   Within a minute your phone should get **"VOX watcher test: it works"**, with the status of all three
   movies and the self-test result. That proves the whole chain from GitHub's servers to your phone.
   If it says **PROBLEM**, the message explains what failed.
5. Done. Scheduled runs start on their own (the first one can take a few minutes to appear).

When you've booked: **Actions → VOX showtime watcher → ··· → Disable workflow**.

### Optional: Telegram as a second channel

Create a bot with @BotFather and copy its token. Send your bot any message, then open
`https://api.telegram.org/bot<TOKEN>/getUpdates` and copy `chat.id`. Add secrets `TELEGRAM_BOT_TOKEN`
and `TELEGRAM_CHAT_ID`. Every alert then goes to both.

## What you'll receive

| When | Title | Priority |
|---|---|---|
| Showtimes appear (3 runs in a row) | SHOWTIMES ARE OUT: … (dates, cinemas, formats, times; tap to book) | max |
| More dates added later | New dates added: … | high |
| A new Dune page shows up on VOX | New Dune listing on VOX: … | high |
| 3+ failed checks in a row | VOX watcher: having trouble checking | high |
| Recovered | VOX watcher: back to normal | default |
| Daily ~10:00 | VOX watcher: still watching | low |

## Run it anywhere else

Plain Python 3.9+, no packages:

```
NTFY_TOPIC=your-topic python3 watcher.py --test   # test notification
NTFY_TOPIC=your-topic python3 watcher.py          # one check (put this in cron)
python3 watcher.py --dry-run                      # print, don't send
python3 -m unittest -v test_watcher.py            # offline tests
```

To watch other movies, edit `TARGETS` at the top of `watcher.py`.
