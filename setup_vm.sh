#!/bin/bash
# Commodity Signals Bot - Oracle VM Setup Script

# 1. Install dependencies
sudo apt-get update
sudo apt-get install -y python3-pip python3-venv git

# 2. Clone the repo
cd ~
git clone https://github.com/deepudil2003/commodity-signals.git
cd commodity-signals

# 3. Setup Virtual Environment
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt

# 4. Create Systemd Service
# Note: Replace YOUR_TOKEN and YOUR_CHAT_ID below or set them in the environment
sudo bash -c 'cat << SERVICE > /etc/systemd/system/commodity-bot.service
[Unit]
Description=Commodity Signals Bot
After=network.target

[Service]
User=ubuntu
WorkingDirectory=/home/ubuntu/commodity-signals
Environment="TELEGRAM_BOT_TOKEN=YOUR_TOKEN"
Environment="TELEGRAM_CHAT_ID=YOUR_CHAT_ID"
ExecStart=/home/ubuntu/commodity-signals/venv/bin/python3 intraday_commodity_signals.py --telegram
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
SERVICE'

# 5. Start and Enable Service
sudo systemctl daemon-reload
sudo systemctl enable commodity-bot
sudo systemctl start commodity-bot

echo "--------------------------------------------------"
echo "Deployment Complete! Bot is running in background."
echo "Check status: sudo systemctl status commodity-bot"
echo "Check logs: journalctl -u commodity-bot -f"
echo "--------------------------------------------------"
