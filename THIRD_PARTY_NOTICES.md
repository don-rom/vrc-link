# Third-party notices

## Code included in this repository

| Component | Where | License | Notes |
|---|---|---|---|
| [hls.js](https://github.com/video-dev/hls.js) 1.7.5 (light build) | `web/hls.light.min.js` | Apache-2.0, © 2017 Dailymotion; parts © 2013-2015 Brightcove | Unmodified. Notice: `web/hls.LICENSE.txt`, full licence text: `web/hls.APACHE-2.0.txt` |

## Installed by `start.sh`, not distributed here

| Component | License | Source |
|---|---|---|
| yt-dlp and its default dependencies | Unlicense; each dependency has its own licence | <https://github.com/yt-dlp/yt-dlp> |
| deno | MIT | <https://github.com/denoland/deno> |

## Programs used at runtime, not distributed here

Python, ffmpeg, rsync, OpenSSH and, on the server, Caddy. Each has its own licence.

## Online services

`series.py` reads titles, teams and episodes from the [Mikai API](https://api.mikai.me/public/docs) and videos from the
Ashdi player. The page credits Mikai and the teams. No Mikai data is stored in this repository.

`hosting/server-setup.sh` uses [sslip.io](https://sslip.io) for the server's address and asks `checkip.amazonaws.com`
or `api.ipify.org` for its public IP.

VRChat, YouTube, Mikai, Ashdi, Oracle and other names belong to their owners. This project is not affiliated with them.
