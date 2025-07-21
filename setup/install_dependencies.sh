#!/bin/bash

echo "🔧 Installing iTrack dependencies..."

# System packages
sudo apt update
sudo apt install -y python3 python3-pip curl jq

# Python venv
python3 -m venv .venv
source .venv/bin/activate

# Python packages
pip install -r requirements.txt

# Data directory
mkdir -p data/flight_logs

echo "✅ iTrack setup complete with virtual environment."
