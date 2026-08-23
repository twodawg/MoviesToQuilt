#!/usr/bin/env bash
# Start the MoviesToQuilt web app.
#   ./run.sh            -> http://localhost:8321
#   PORT=9000 ./run.sh  -> custom port
set -euo pipefail
cd "$(dirname "$0")"

# Make sure ffmpeg/ffprobe are on PATH (conda install location)
for d in "$HOME/miniconda3/bin" "$HOME/anaconda3/bin" /usr/bin; do
  if [ -x "$d/ffmpeg" ] && [ -x "$d/ffprobe" ]; then
    export PATH="$d:$PATH"
    break
  fi
done

python3 -c "import fastapi, uvicorn, PIL" 2>/dev/null || pip install fastapi uvicorn pillow

exec python3 server.py
