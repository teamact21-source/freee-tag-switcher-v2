#!/bin/zsh
# ダブルクリックで起動（初回は自動で環境を作ります）
cd "$(dirname "$0")"
if [ ! -x .venv/bin/python ]; then
  uv venv .venv && uv pip install --python .venv/bin/python -r requirements.txt
fi
exec .venv/bin/python run.py
