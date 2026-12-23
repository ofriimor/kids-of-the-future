# Moving the Telegram gateway off the home PC

Today the gateway (`python -m app.gateway`) runs on the home PC and Tailscale
Funnel publishes it at `https://ofri.tail17c98f.ts.net`. When the PC sleeps or
is off, nothing plays. This guide moves it to a free cloud VM, with a rollback
that takes one setting.

## Where to run it

| Option | Cost | Outbound traffic | CPU / RAM | Sleeps? | Verdict |
|---|---|---|---|---|---|
| **Oracle Cloud Always Free, Ampere A1** | $0 in the home region | 10 TB / month free | up to 2 OCPU / 12 GB free (1 OCPU / 2 GB is enough) | No, but *idle* instances can be reclaimed (see below) | **Recommended** |
| Oracle Always Free, AMD micro | $0 | 10 TB / month | 1/8 OCPU, 1 GB | Same reclaim rule (CPU + network only) | Works, slower; backup choice |
| Google Cloud e2-micro (free tier) | $0 for the VM | **1 GB / month** free, then billed | 0.25-2 vCPU, 1 GB | No | Not suitable: one viewer-hour is ~0.5 GB |
| Render / Railway / Fly.io free plans | $0 to a credit limit | small | small | Render free services sleep; others are trials or credits | Not suitable for an always-on login |
| Vercel / Cloudflare Workers | - | - | - | No long-running process | Can't hold a Telegram login |
| Home PC (today) | $0 (electricity) | home upload speed | plenty | when the PC sleeps | Keep as the rollback |

Facts for Oracle are from its Always Free page
(docs.oracle.com/en-us/iaas/Content/FreeTier/resourceref.htm, read on
2026-12-09): A1 "1,500 OCPU hours and 9,000 GB hours per month for free"
(2 OCPU / 12 GB), "10 TB per month of outbound data", 200 GB block storage.
Idle rule: an Always Free instance may be reclaimed when, over 7 days, the
95th-percentile CPU, network **and** (A1 only) memory are all under 20%. A
1 OCPU / 2 GB A1 instance with the gateway's 384 MB video cache stays above
20% memory once the cache fills, so it should not count as idle. Oracle does
not promise this, so check the instance in the console now and then.

Other numbers to know:
- Measured on the home PC (2026-12-09): one viewer needs ~141 KB/s; the gateway
  served 20 viewers at once with no errors, ~5.7 MB/s in total.
- Oracle asks for a payment card at sign-up to verify identity. Always Free
  resources are not charged; do **not** upgrade the account to Pay As You Go
  unless you decide to (that is what allows charges).
- Pick the home region once, it can't be changed: Israel Central (Jerusalem)
  or Germany Central (Frankfurt) are close to Telegram's European servers.
  If A1 says "out of host capacity", try another availability domain or later.

## Safety rules of the move

- The VM gets **its own new Telegram login** (a new device on the same
  account). The PC's session is never copied: one login key on two
  machines is exactly what made Telegram revoke the session before.
- Both gateways can run at the same time (different logins). Vercel uses the
  one in `RKTV_TELEGRAM_GATEWAY_URL`; switching is one setting, and so is
  rolling back.
- The VM opens no port to the internet: the gateway listens on 127.0.0.1 and
  Tailscale Funnel carries HTTPS to it. Leave Oracle's firewall closed.

## Steps

What only you can do is marked **(you)**: accounts, codes and passwords.

1. **(you)** Sign up at cloud.oracle.com (Always Free; card verification).
2. **(you)** Create a VM: *Compute > Instances > Create*. Image: Canonical
   Ubuntu 24.04. Shape: *Ampere > VM.Standard.A1.Flex*, 1 OCPU, 2 GB.
   Add your SSH public key (or let Oracle generate one and download it).
3. **(you)** Connect: `ssh -i <key> ubuntu@<public IP>`. Then:
   ```bash
   curl -fsSL https://raw.githubusercontent.com/ofriimor/kids-of-the-future/main/deploy/cloud-gateway/setup.sh -o setup.sh
   bash setup.sh
   ```
4. Copy the settings from the PC (from the project folder, in PowerShell):
   ```powershell
   scp -i <key> .env ubuntu@<public IP>:/tmp/rktv.env
   ```
   On the VM:
   ```bash
   sudo install -o rktv -g rktv -m 600 /tmp/rktv.env /opt/rktv/.env && rm /tmp/rktv.env
   echo RKTV_GATEWAY_CACHE_MB=384 | sudo tee -a /opt/rktv/.env >/dev/null
   ```
5. **(you)** Telegram login for the VM (phone number, the code Telegram
   sends, and your 2-step password if you have one):
   ```bash
   cd /opt/rktv && sudo -u rktv .venv/bin/python -m scripts.telegram_login
   sudo systemctl start rktv-gateway && sleep 5 && curl -s 127.0.0.1:8787/health
   ```
6. **(you)** Tailscale (approve the machine in the browser link it prints):
   ```bash
   sudo tailscale up --hostname rktv-gw
   sudo tailscale funnel --bg 8787
   ```
   The address is `https://rktv-gw.tail17c98f.ts.net`.
7. Test it from the PC before switching anything:
   ```
   python -m scripts.status --gateway https://rktv-gw.tail17c98f.ts.net
   ```
   All three lines must say OK.
8. Switch: in Vercel set `RKTV_TELEGRAM_GATEWAY_URL` to the new address and
   redeploy. The token stays the same.
9. Verify with the PC's gateway **stopped**
   (`Stop-ScheduledTask -TaskName "RetroKidsTV Gateway"`): live channel and a
   library episode must play and seek. Only then is the move done.
10. Keep the PC's task disabled but installed for a while
    (`Disable-ScheduledTask -TaskName "RetroKidsTV Gateway"`).

## Rollback (any time)

1. `Enable-ScheduledTask` and `Start-ScheduledTask -TaskName "RetroKidsTV Gateway"` on the PC.
2. Set `RKTV_TELEGRAM_GATEWAY_URL` back to `https://ofri.tail17c98f.ts.net` in
   Vercel and redeploy.

## Running it

- Health: `/status` on the site (green or red), or
  `python -m scripts.status --gateway https://rktv-gw.tail17c98f.ts.net`.
- Logs on the VM: `journalctl -u rktv-gateway -n 100` and `/opt/rktv/data/gateway.log`.
- New catalog or code: `bash /opt/rktv/deploy/cloud-gateway/update.sh`.
- systemd restarts a crashed gateway, at most 6 times in 15 minutes. If
  Telegram revokes the login, the gateway stops contacting Telegram and
  reports it in health checks; log in again (step 5) and restart.
- To retire the VM's login: Telegram > Settings > Devices > end that session.
