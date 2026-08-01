# AWS Deploy Guide (EC2) — Premium Selling Bot

Bot polling-based hai, isliye koi public IP/domain/port ki zarurat nahi. Sabse sasta
setup: **1 EC2 t3.micro (Ubuntu 24.04)**, outbound internet on, inbound sirf SSH.

---

## 0. Pehle (zaruri)

1. @BotFather → `/revoke` purana token → naya token lo (purana token code me leak hua tha).
2. EC2 launch: Ubuntu 24.04, t3.micro (ya t4g.small ARM), 8–20 GB gp3 EBS.
3. Security group: **Inbound = SSH (22) sirf apne IP se**. Outbound = all. Bas.

---

## Option A — systemd (recommended, simple)

```bash
ssh ubuntu@<EC2-PUBLIC-IP>

sudo apt update && sudo apt install -y python3-venv git
sudo useradd -r -s /usr/sbin/nologin botuser
sudo mkdir -p /opt/selling-bot /var/lib/selling-bot

# code upload (local machine se)
#   scp selling_bot.py requirements.txt ubuntu@<IP>:/tmp/
sudo cp /tmp/selling_bot.py /tmp/requirements.txt /opt/selling-bot/

sudo python3 -m venv /opt/selling-bot/venv
sudo /opt/selling-bot/venv/bin/pip install -r /opt/selling-bot/requirements.txt

# env file
sudo tee /opt/selling-bot/.env >/dev/null <<'EOF'
BOT_TOKEN=<naya-token>
OWNER_ID=<apna-telegram-numeric-id>
OWNER_USERNAME=<username-bina-@>
SUPPORT_WHATSAPP=<digits>
DATABASE_NAME=/var/lib/selling-bot/database.db
EOF
sudo chmod 600 /opt/selling-bot/.env
sudo chown -R botuser:botuser /opt/selling-bot /var/lib/selling-bot

# service
sudo cp deploy/selling-bot.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now selling-bot
```

Check:

```bash
systemctl status selling-bot
journalctl -u selling-bot -f       # live logs
sudo systemctl restart selling-bot # code update ke baad
```

Purani `database.db` migrate karni ho:

```bash
scp database.db ubuntu@<IP>:/tmp/
sudo cp /tmp/database.db /var/lib/selling-bot/database.db
sudo chown botuser:botuser /var/lib/selling-bot/database.db
sudo systemctl restart selling-bot
```

---

## Option B — Docker

```bash
sudo apt install -y docker.io docker-compose-v2
cp .env.example .env && nano .env      # values bharo
sudo docker compose up -d --build
sudo docker compose logs -f
```

DB docker volume `bot-data` me persist hoti hai (`/data/database.db`).

---

## Zaruri baatein

- **Sirf ek instance chalao.** Do jagah same token par polling = `Conflict: terminated by other getUpdates`. Local bot band karke EC2 par chalao.
- **Backup:** roz DB copy S3 par —
  ```bash
  # crontab -e (root)
  0 3 * * * sqlite3 /var/lib/selling-bot/database.db ".backup /tmp/db.bak" && aws s3 cp /tmp/db.bak s3://<bucket>/selling-bot/$(date +\%F).db
  ```
  (EC2 role me `s3:PutObject` permission do; access key file me na rakho.)
- **Secrets:** `.env` (chmod 600) ya AWS SSM Parameter Store / Secrets Manager. Token kabhi code/git me nahi.
- **Job queue:** auto-revoke, demo auto-delete, expiry purge, screenshot reminder — sab `python-telegram-bot[job-queue]` par depend karte hain, jo requirements.txt me hai.
- **Restart-safe:** orders, subscriptions, audio, delivered-media sab SQLite me hain, restart par kuch nahi khota.
- **Disk:** videos file_id se bhejte hain (server par store nahi hote), to 8 GB kaafi hai; logs rotate ho jate hain (systemd/journald ya docker json-file limits).
