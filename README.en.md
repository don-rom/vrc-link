# VRC Link

[Українська](README.md) · **English**

Pick a file from your PC or paste a link, get a URL for a VRChat video player. Runs on Linux: your PC prepares
an HLS stream, and your own free server can deliver it to your friends. The web interface is in Ukrainian only.

> [!IMPORTANT]
> **Only for videos you have the rights to.** The program supplies no videos and cannot tell whether you may show
> one: that is your responsibility. See [Videos from websites](#videos-from-websites).

> [!NOTE]
> **Made with AI.** Much of the code and documentation was written with an AI assistant (Claude by Anthropic).
> The author set the tasks, reviewed the results and tested the program on their own system.

An unofficial project, not affiliated with or endorsed by VRChat Inc.

## Installation

> [!IMPORTANT]
> **Tested on Arch Linux only** (EndeavourOS, AMD Radeon GPU). The steps for other distributions, and for NVIDIA and
> Intel GPUs, are theoretical: written from documentation and never tested. Package names may differ. If something
> does not match, please open an issue.

You need Python 3.11 or newer, a full `ffmpeg` with an H.264 encoder, and `git`. `rsync` and `openssh` are only for the
[server for friends](#friends-over-the-internet).

### Step 1. System packages

**Arch, EndeavourOS, Manjaro (tested on EndeavourOS):**

```bash
sudo pacman -S --needed python ffmpeg git rsync openssh
```

**Debian 12+, Ubuntu 24.04+, Linux Mint 22+ (untested):**

```bash
sudo apt update
sudo apt install python3 python3-venv ffmpeg git rsync openssh-client
```

The system Python in Ubuntu 22.04 and Mint 21 is too old (3.10): upgrade, or use distrobox as below.

**Fedora (untested).** The stock `ffmpeg-free` lacks the needed encoder, so the full build comes from
[RPM Fusion](https://rpmfusion.org):

```bash
sudo dnf install https://mirrors.rpmfusion.org/free/fedora/rpmfusion-free-release-$(rpm -E %fedora).noarch.rpm
sudo dnf swap ffmpeg-free ffmpeg --allowerasing
sudo dnf install python3 ffmpeg git rsync openssh-clients
```

**openSUSE Tumbleweed, Leap 16 (untested).** The full `ffmpeg` is in
[Packman](https://en.opensuse.org/SDB:Installing_codecs_from_Packman_repositories):

```bash
sudo zypper install opi python3 git rsync openssh-clients
opi codecs
```

**Bazzite, SteamOS, Fedora Atomic and others (untested).** Where system packages cannot be installed or are too old, use a
[distrobox](https://distrobox.it) container, and run the program inside it:

```bash
distrobox create --name vrc-link --image archlinux:latest
distrobox enter vrc-link
sudo pacman -Syu --needed python ffmpeg git rsync openssh
```

### Step 2. Check

```bash
python3 --version
ffmpeg -hide_banner -encoders | grep -E 'libx264|h264_vaapi|h264_nvenc'
```

You should see Python 3.11 or newer and a `libx264` line. That is enough: the program works on any CPU.

### Step 3. Start

```bash
git clone https://github.com/don-rom/vrc-link.git
cd vrc-link
./start.sh
```

Open http://localhost:8787. The first start downloads yt-dlp into `.venv` and does not change your system. Stop with
Ctrl+C. yt-dlp is updated once a day at start, or at once with `./start.sh --update`.

### GPU (optional)

A GPU speeds up encoding. The program tries it by itself and falls back to the CPU.

| GPU | What it needs | Status |
|---|---|---|
| AMD | Mesa with VA-API. Arch: `mesa`; Debian, Ubuntu: `mesa-va-drivers`; Fedora: `mesa-va-drivers-freeworld` from RPM Fusion; openSUSE: Mesa from Packman | tested on Arch only |
| Intel | a VA-API driver. Arch: `intel-media-driver`; Debian, Ubuntu: `intel-media-va-driver-non-free`; Fedora, openSUSE: `intel-media-driver` | untested |
| NVIDIA | the proprietary NVIDIA driver with NVENC (`nvidia-smi` should list the GPU) | untested |

For AMD and Intel, check with `vainfo` (package `libva-utils`; `vainfo` on Debian and Ubuntu): look for `VAProfileH264`
with `VAEntrypointEncSlice`.

### Start at login (optional)

For distributions with systemd. Run in the `vrc-link` folder:

```bash
mkdir -p ~/.config/systemd/user
cat > ~/.config/systemd/user/vrc-link.service <<EOF
[Unit]
Description=VRC Link

[Service]
ExecStart=/bin/bash "$PWD/start.sh"
Restart=on-failure

[Install]
WantedBy=default.target
EOF
systemctl --user daemon-reload
systemctl --user enable --now vrc-link
```

Turn off: `systemctl --user disable --now vrc-link`. Log: `journalctl --user -u vrc-link`.

### Updating and removing

Update: `git pull` in the `vrc-link` folder, then start again. Remove: turn off the login start if you use it, and delete the
folder. Its `data` subfolder holds the prepared videos, cookies and the server key.

## In VRChat

In VRChat, turn on "Allow Untrusted URLs", join a non-public instance of a world with an AVPro player, and paste the
link. If it plays in the browser but not in VRChat on Linux, run `xdg-open steam://unlockh264`, restart Steam, and try
[Proton-RTSP](https://github.com/SpookySkeletons/proton-ge-rtsp/releases)
([background](https://vronlinux.org/docs/games/vrchat/video_players/)).

A `127.0.0.1` link works only on this PC. `./start.sh --lan` lets devices in your home network watch; if they cannot connect, open TCP port
8787 in your firewall.

## Friends over the internet

A separate server delivers the videos, while your PC still prepares them. The steps for a free Oracle Cloud server are
in [hosting/README.md](hosting/README.md) (in Ukrainian): `python3 hosting/publish.py setup` creates the server's
setup script, `python3 hosting/publish.py connect IP` links the server. After that, finished videos upload by
themselves. This needs `rsync` and `openssh`.

## Videos from websites

Links are opened with [yt-dlp](https://github.com/yt-dlp/yt-dlp), which `start.sh` installs separately from PyPI.
Only [Mikai](#anime-from-mikai) has support of its own. Before you paste a link, check two things:

1. **You may copy and show the video.** You may if it is yours, has a free licence such as Creative Commons, is in the
   public domain, or the author gave you permission.
2. **The site allows downloading.** The [YouTube terms](https://www.youtube.com/t/terms), for example, forbid it without
   permission from the service or the rights holder. Export your own video from YouTube Studio and add it as a file.

Live streams and DRM-protected videos are not supported, and the program does not get around protection.

For your own private videos you can add a cookies file on the page. It is as good as your password: it stays in
`data/cookies.txt`, so never share it. A site may restrict an account for automated downloads.

### Anime from Mikai

Paste the address of an anime page from [mikai.me](https://mikai.me), a Ukrainian site, then pick a dub and an episode.
A finished card has a button that prepares the next episode with the same settings.

- Episodes and team names come from the [open Mikai API](https://api.mikai.me/public/docs), the video from the Ashdi
  player. Episodes missing from that player are not listed.
- Licensed anime is not on Mikai: you get a link to the official site instead.
- Mikai's rules forbid mass copying of videos and mirrors of its catalogue or player, so episodes are prepared one at a
  time. Do not publish them for everyone.
- Neither Mikai nor this project gives you rights to the anime itself. Whether you may copy it and show it to friends
  depends on the rights holder and the laws of your country. This project is not affiliated with Mikai or Ashdi.

## Options and tests

- `--limit-gb 100`: disk space for prepared videos (30 GB by default, the longest unwatched are removed first)
- `--port 9000`: another port
- `./start.sh --test`: run the tests offline; the page tests need Playwright and are skipped without it

## Licence

Code: [MIT](LICENSE). `web` includes hls.js under the Apache License 2.0, see
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
