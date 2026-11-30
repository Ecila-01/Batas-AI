# Deploy Batas AI alongside Kanaemu

The frontend stays at `https://batas-ai-three.vercel.app`. The Node API and Python AI service run in Docker on the Ubuntu VPS. The existing Kanaemu Caddy container handles HTTPS for `batas.wifraim.dev` and routes it to the Node API.

## 1. DNS

In Porkbun, create an `A` record with host `batas`, answer `15.235.252.254`, and TTL `600`. This points `batas.wifraim.dev` to the same VPS as the existing SSH hostname without changing the other sites.

## 2. Move the code to the VPS

Commit and push these deployment files from the local checkout first. Docker and Compose are already installed on the VPS. This repository is private, so create a dedicated read-only GitHub deploy key for this VPS:

```bash
mkdir -p ~/.ssh
chmod 700 ~/.ssh
ssh-keygen -t ed25519 -f ~/.ssh/batas_ai_deploy -C "batas-ai-vps" -N ""
cat ~/.ssh/batas_ai_deploy.pub
```

Add the public key in GitHub repository Settings > Deploy keys > Add deploy key, leaving Allow write access unchecked. Never share or upload the file without `.pub`. Then clone using that key:

```bash
GIT_SSH_COMMAND='ssh -i ~/.ssh/batas_ai_deploy -o IdentitiesOnly=yes' git clone git@github.com:Ecila-01/Batas-AI.git ~/batas-ai
cd ~/batas-ai
```

If `~/batas-ai` already exists, use the same `GIT_SSH_COMMAND` prefix with `git pull` in that directory. The first SSH connection may ask you to verify GitHub's host fingerprint.

## 3. Set backend variables

Copy the example files and fill their placeholder values with the current backend deployment's variables:

```bash
cp server/.env.example server/.env
cp ai_service/.env.example ai_service/.env
nano server/.env
nano ai_service/.env
chmod 600 server/.env ai_service/.env
```

Keep `CLIENT_URL=https://batas-ai-three.vercel.app` in `server/.env` (or use the exact production Vercel origin if different). Compose supplies `AI_SERVICE_URL=http://ai-service:8000`. Keep MongoDB, Cloudinary, Qdrant, and AI credentials only on the VPS.

## 4. Start the backend

```bash
cd ~/batas-ai
docker compose up -d --build
docker compose ps
docker compose logs --tail=100 server ai-service
```

The Node service joins the existing `kanaemu-vps_app` Docker network as `batas-api`. The Python service stays private to Batas. This Compose project does not publish ports or start a second Caddy container.

## 5. Add the route to the existing Caddy

The existing Caddyfile is `/home/ubuntu/kanaemu-migration/vps-deployment/Caddyfile.backend-vps`. Back it up and append this block after the existing site blocks:

```bash
sudo cp /home/ubuntu/kanaemu-migration/vps-deployment/Caddyfile.backend-vps /home/ubuntu/kanaemu-migration/vps-deployment/Caddyfile.backend-vps.bak
sudo nano /home/ubuntu/kanaemu-migration/vps-deployment/Caddyfile.backend-vps
```

```caddyfile
batas.wifraim.dev {
    encode zstd gzip
    reverse_proxy batas-api:5000
}
```

Validate before reloading the running proxy:

```bash
docker exec kanaemu-bot-vps-edge-1 caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
docker exec kanaemu-bot-vps-edge-1 caddy reload --config /etc/caddy/Caddyfile --adapter caddyfile
```

Open `https://batas.wifraim.dev/api/ping` and expect `pong`. If HTTPS fails, check DNS and `docker logs --tail=100 kanaemu-bot-vps-edge-1`.

## 6. Connect Vercel

Set the frontend project's Vercel Production environment variable `VITE_API_URL=https://batas.wifraim.dev` and redeploy. Vite embeds the value at build time. The frontend keeps its default Vercel URL.

## Later updates

```bash
cd ~/batas-ai
GIT_SSH_COMMAND='ssh -i ~/.ssh/batas_ai_deploy -o IdentitiesOnly=yes' git pull
docker compose up -d --build
```
