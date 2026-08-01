# Railway Deploy — Premium Selling Bot (bina bakchodi)

Bot **polling** par chalta hai → koi port, domain ya webhook ki zarurat nahi.
Railway isko `Dockerfile` se build karega (`railway.json` me set hai).

---

## 1. Repo push karo

```bash
git init
git add .
git commit -m "bot"
git remote add origin <your-github-repo>
git push -u origin main
```

`.env` / `database.db` kabhi commit na karo (`.gitignore` me already hai).

## 2. Railway project banao

1. railway.app → **New Project → Deploy from GitHub repo** → apna repo choose karo.
2. Build automatically Dockerfile use karega. Kuch set karne ki zarurat nahi.

## 3. Volume add karo (DB persist ke liye — ZARURI)

Service → **Settings → Volumes → Add Volume**
- Mount path: `/data`
- Size: 1 GB kaafi hai

Volume ke bina har redeploy par database reset ho jayega.

## 4. Variables set karo

Service → **Variables → Raw Editor** me paste karo:

```
BOT_TOKEN=<BotFather se naya token>
OWNER_ID=<apna telegram numeric id>
OWNER_USERNAME=<username bina @>
SUPPORT_WHATSAPP=<digits, e.g. 48699524127>
DATABASE_NAME=/data/database.db
```

`DATABASE_NAME` bilkul `/data/database.db` hi rakho (volume path).

## 5. Deploy

Save karte hi deploy start ho jayega. **Deployments → View Logs** me
`Application started` type logs dikhne chahiye. Telegram me `/start` bhejo.

---

## Purani database.db upload karni ho

Railway CLI se:

```bash
npm i -g @railway/cli
railway login
railway link          # apna project choose karo
railway run bash      # ek shell milega jisme volume mounted hai
# doosre terminal me file bhejne ka aasan tareeqa: bot me /start ke bajaye
# fresh DB use karo, ya EC2/local se sqlite dump bana ke S3/Drive link se
# `curl -o /data/database.db <link>` chala do us shell me.
```

Sabse simple: fresh DB se shuru karo — products/media admin panel se dobara set ho jate hain.

---

## Zaruri baatein

- **Sirf ek instance.** `numReplicas: 1` set hai. Local ya EC2 par same token
  se bot band rakho, warna `Conflict: terminated by other getUpdates` aayega.
- **Backup:** kabhi kabhi `railway run cp /data/database.db ./backup.db` chala lo.
- **Redeploy:** git push → auto redeploy. Orders/subscriptions/audio sab
  `/data/database.db` me hain, kuch nahi khota.
- **Sleeping:** Railway ke "App Sleeping" feature ko OFF rakho (Settings), warna
  polling ruk jayegi.
- **Token leak:** purana token `/revoke` karke naya hi use karo.
