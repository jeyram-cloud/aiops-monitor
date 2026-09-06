# Publishing aiops-monitor to GitHub Container Registry (ghcr.io)

After publishing, your friend does **only**:

```bash
docker pull ghcr.io/jeyram-cloud/aiops-monitor:1.0.0
docker run -d --name aiops -p 5050:5050 \
  -v ~/.vagrant.d:/home/aiops/.vagrant.d:ro \
  -v ~/.ssh:/home/aiops/.ssh:ro \
  --restart unless-stopped \
  ghcr.io/jeyram-cloud/aiops-monitor:1.0.0
```

Two commands. No tarball transfer, no build, no extract.

---

## Step 1 — Create a GitHub Personal Access Token (PAT)

1. Go to https://github.com/settings/tokens
2. Click **"Generate new token"** → **"Generate new token (classic)"**
3. **Note**: "ghcr.io push for aiops-monitor"
4. **Expiration**: 90 days (or your preference)
5. **Scopes** — check ONLY these:
   - `write:packages`  ← required
   - `read:packages`   ← required
   - `delete:packages` ← optional (for cleanup)
6. Click **"Generate token"**
7. **COPY THE TOKEN NOW** — you can't see it again (looks like `ghp_xxxxxxxx...`)

---

## Step 2 — Login from your Mac

```bash
echo "ghp_xxxxxxxxxxxxxxxxxxxx" | docker login ghcr.io -u jeyram-cloud --password-stdin
```

You should see:
```
Login Succeeded
```

The token is now saved in `~/.docker/config.json` — you won't need to re-enter it.

---

## Step 3 — Tag and push the image

```bash
# Tag the locally-built image with your ghcr.io path
docker tag aiops-monitor:1.0.0 ghcr.io/jeyram-cloud/aiops-monitor:1.0.0

# Push it (multi-arch — both linux/arm64 AND linux/amd64)
docker push ghcr.io/jeyram-cloud/aiops-monitor:1.0.0
```

First push takes 5-15 minutes depending on bandwidth (526 MB compressed).
You'll see upload progress for each layer.

---

## Step 4 — Make the package public (so friends can pull without auth)

1. Go to https://github.com/jeyram-cloud?tab=packages
2. Click on the **aiops-monitor** package
3. **Package settings** (right side) → scroll to **"Danger Zone"**
4. Click **"Change package visibility"** → **"Public"**
5. Confirm

OR via API:
```bash
gh api -X PATCH \
    /user/packages/container/aiops-monitor/1.0.0/visibility \
    -H "Authorization: Bearer ghp_xxx" \
    -H "Accept: application/vnd.github+json" \
    -d '{"visibility":"public"}'
```

---

## Step 5 — Friend runs ONE command

```bash
docker pull ghcr.io/jeyram-cloud/aiops-monitor:1.0.0
docker run -d --name aiops -p 5050:5050 \
  -v ~/.vagrant.d:/home/aiops/.vagrant.d:ro \
  -v ~/.ssh:/home/aiops/.ssh:ro \
  --restart unless-stopped \
  ghcr.io/jeyram-cloud/aiops-monitor:1.0.0
```

And opens `http://localhost:5050/hub.html`. Done.

---

## After you bump the version (e.g., 1.1.0)

```bash
# rebuild locally
cd ~/docker-build
docker buildx build --platform linux/arm64,linux/amd64 \
    --tag aiops-monitor:1.1.0 --output type=image .

# retag + push
docker tag aiops-monitor:1.1.0 ghcr.io/jeyram-cloud/aiops-monitor:1.1.0
docker push ghcr.io/jeyram-cloud/aiops-monitor:1.1.0

# also push :latest so friends who don't pin a tag get the newest
docker tag aiops-monitor:1.1.0 ghcr.io/jeyram-cloud/aiops-monitor:latest
docker push ghcr.io/jeyram-cloud/aiops-monitor:latest
```

---

## Troubleshooting

**`unauthorized: authentication required`** when pulling a public image → the
image is set to private. Re-do Step 4 to make it public.

**`requested access to the resource is denied` during push** → your PAT
doesn't have `write:packages`. Re-do Step 1 with that scope checked.

**`denied: requested access to the resource is denied`** during push → the
PAT works but the repo doesn't allow that user to push. Confirm with:
```bash
echo "$PAT" | docker login ghcr.io -u jeyram-cloud --password-stdin
docker push ghcr.io/jeyram-cloud/aiops-monitor:1.0.0
```
And check the package isn't claimed by another user (rename your scope to
match the package name).

**Image is huge (526 MB)** → most of it is the python venv. If you want it
smaller, add a `.dockerignore` file that excludes `**/__pycache__` and
`**/.pytest_cache`. But for an internal tool, 526 MB is fine.
