# Running the arb bot on a server near the exchanges

**Why:** real 1-contract attempts lose the race to Polymarket. The bot reacts
in ~0.01s, but each order still takes ~0.1-0.15s to reach the exchange and
come back, and Polymarket's cheap quote is usually gone in less than that.

**Where the time goes (measured 2026-10-12 from Michael's PC, Los Angeles):**

| Leg | Time |
|---|---|
| PC -> exchange edge (Kalshi: AWS CloudFront `lax53`; Polymarket: Cloudflare) | 2-29 ms |
| Full order round trip, kept-open connection | ~100-150 ms |
| Full order round trip, new connection | ~290 ms |

The edges are close, so most of the order time is edge -> exchange servers,
which are most likely on the US east coast. A server **in AWS us-east-1
(N. Virginia)** should cut each order to a few tens of milliseconds.
Verify this before committing: run the latency check in step 4
from a trial server first.

## Steps (about 1 hour, ~$10-40/month)

1. Create an AWS account (or Google Cloud / any provider with a Virginia
   region). Launch a small Linux VM in **us-east-1**: 2 vCPU / 4 GB RAM is
   plenty (e.g. AWS `t3.medium`, ~$30/month; `t3.small` ~$15 may do).
2. On the VM: install Python 3.11 and git, clone this repo, then
   `pip install -r requirements.txt` (plus `polymarket-us`, `websockets`,
   `cryptography`, `python-dotenv`, `requests`).
3. Copy over, **securely** (scp, never paste into chat or commit):
   - `.env`
   - the Kalshi private key file named by `KALSHI_PRIVATE_KEY_PATH`
     (update that path in `.env` on the server).
4. Measure before switching: from the VM, time a few unfillable orders
   (the same "buy at $0.01" check used on 2026-10-12) on both venues and
   compare with the PC numbers above. Only move if it's clearly faster.
5. Run the bots under `systemd` (auto-restart on crash/reboot) instead of
   `tools/watchdog.ps1`:
   `python -u -m bot.live_detector` and `python -u -m bot.main`.
6. **Stop the bots on the PC** once the server runs them - two copies
   trading the same account would double every order.

## Things to keep in mind

- The server holds real trading keys: use SSH keys only (no passwords),
  keep it patched, and restrict inbound ports to SSH.
- `data/` and `logs/` then live on the server; pull them back to look at
  results (`scp`, or ask Claude to read them over SSH).
- Kalshi/Polymarket terms: both allow API trading from cloud servers, but
  Polymarket US is US-only - a US region is required anyway.
