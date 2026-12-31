#!/usr/bin/env bash
# Перший запуск ставить yt-dlp у теку .venv поруч; систему не змінює.
#   ./start.sh            запустити програму (усі параметри: ./start.sh --help)
#   ./start.sh --update   спершу оновити yt-dlp, навіть якщо сьогодні вже оновлювали
#   ./start.sh --test     прогнати тести
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"
py=.venv/bin/python

update=
if [ "${1:-}" = --update ]; then update=1; shift; fi

command -v python3 >/dev/null || { echo "Встановіть python3."; exit 1; }
command -v ffmpeg >/dev/null || { echo "Встановіть ffmpeg."; exit 1; }
python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' ||
  { echo "Потрібен Python 3.11 або новіший: для старіших yt-dlp більше не оновлюється."; exit 1; }

# Після оновлення системного Python старе середовище перестає працювати, тоді створюємо його заново.
if ! $py -c 'import pip' 2>/dev/null; then
  python3 -m venv --clear .venv || { rm -rf .venv; echo "Не вдалося створити .venv. Встановіть пакет python3-venv."; exit 1; }
fi

# Сайти часто змінюються, тому раз на добу оновлюємо yt-dlp. Без інтернету працюємо з наявним.
if [ -n "$update" ] || [ -z "$(find .venv/updated -mtime -1 2>/dev/null)" ]; then
  echo "Оновлюю yt-dlp..."
  pip="$py -m pip install -q --disable-pip-version-check -U"
  if $pip "yt-dlp[default]"; then touch .venv/updated; fi
  $pip deno || echo "Не вдалося встановити deno: деякі відео з YouTube можуть не відкритися."
  $py -c 'import yt_dlp' 2>/dev/null || { echo "Не вдалося встановити yt-dlp. Перевірте інтернет."; exit 1; }
fi

export PATH="$PWD/.venv/bin:$PATH"   # тут лежить deno, потрібний yt-dlp для YouTube
if [ "${1:-}" = --test ]; then shift; exec $py -m unittest discover -s tests "$@"; fi
exec $py server.py "$@"
