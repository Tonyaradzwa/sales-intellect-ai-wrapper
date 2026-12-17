# Sales Intellect AI Wrapper

[Sales Intellect](https://developer.salesintellectpos.com/) is a point-of-sale (POS) system. This app adds a plain/natural language way to update it. Staff can paste or type a free-form list of product names and inventory counts, or paste a list (e.g. from WhatsApp, notes app) and the app turns the text it into real Sales Intellect records.

Most lines are matched to products using simple rules, and a Claude agent is only used for the lines those rules can't match.

- **Submit GRN:** turn a delivery note into a Goods Received Note.
- **Adjust Stock Counts:** increase, decrease or set stock levels for existing products.

## What you'll need

- **Sales Intellect API token:** lets the app read and update your account. See the [developer docs](https://developer.salesintellectpos.com/) to generate one.
- **Anthropic API key:** lets the app use Claude. Get one from [console.anthropic.com](https://console.anthropic.com); usage is billed to your account.
- **Python 3.10+ and Node.js 18+**, installed on the computer that runs the app.
- **AWS account, Cloudflare account and a domain name** *(optional)*: only needed if you want to host the app online (see [Deploy it](#deploy-it-recommended-for-daily-use)).

## Run it on your machine

```bash
git clone https://github.com/Tonyaradzwa/sales-intellect-ai-wrapper.git
cd sales-intellect-ai-wrapper

python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
npm install -g @anthropic-ai/claude-code   # the AI agent runs through this

cp .env.example .env    # then fill in SI_API_TOKEN and ANTHROPIC_API_KEY

# Run the app
./run.sh
```

Open <http://localhost:8501> and click **Refresh Catalog**. This downloads your product list from Sales Intellect and saves a copy, which the app uses to match the lines staff type in. The app doesn't update this copy automatically, so if you add, rename or remove products in Sales Intellect, click Refresh Catalog again. Otherwise those products won't be matched correctly.

> **Always click Refresh Catalog after adding or updating a product to keep the caches fresh.**

If parsing fails on a new machine, run `claude` once in this folder to accept its terms, then restart.

## Architecture

![Architecture diagram: a staff browser reaches the Streamlit frontend, optionally through Cloudflare. Streamlit calls the Flask backend, which matches products against the catalog cache, sends unmatched lines to the Claude agent, and reads the catalog and writes GRNs and inventory updates to Sales Intellect.](docs/architecture.png)

Parts with dashed outlines are optional: the app can run on your own machine or on an EC2 server, and Cloudflare is only needed if you host it online. To keep AI costs low, each line is matched from cheapest to most expensive method: an exact name match, then a match remembered from earlier (this memory is cleared when you refresh the catalog), then a close name match, and lastly, the Claude agent.

Key files: `app.py` and `pages/` (frontend), `server.py` (backend), `client.py` (Sales Intellect calls), `deploy/`, `.env.example` (settings).

## Deploy it (recommended for daily use)

Running the app on your own computer can be inconvenient to non-technical staff, since they need to clone, pull latest changes and run manually on their terminal. Staff also won't be able to  reach the app from their mobile devices. Instead, we recommend hosting it on an AWS EC2 server, with Cloudflare managing who can access it. Before you start, you'll need a **domain name**.

1. **Create the server:** EC2, Amazon Linux 2023, `t3.small` or larger, SSH from your IP only. Don't open HTTP/HTTPS ports: all traffic will come through Cloudflare.
2. **Get the code:**
   ```bash
   ssh ec2-user@<instance-ip>
   sudo dnf install -y git
   git clone https://github.com/Tonyaradzwa/sales-intellect-ai-wrapper.git /home/ec2-user/app
   cd /home/ec2-user/app
   cp .env.example .env && nano .env    # fill in SI_API_TOKEN and ANTHROPIC_API_KEY
   ```
3. **Run setup** (safe to re-run): `./deploy/setup.sh`
4. **Connect your domain with a Cloudflare Tunnel.** The tunnel links your server to Cloudflare without opening any ports. In the Cloudflare dashboard (Networking > Tunnels, or Zero Trust > Networks > Tunnels):
   - Create a tunnel and give it a name.
   - Choose Linux, copy the install command it shows (it includes a token) and run it on the server.
   - Add a route: hostname `app.<yourdomain>`, service `http://localhost:8501`. Cloudflare creates the DNS record for you.

   See [Create a tunnel (dashboard)](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/get-started/create-remote-tunnel/).
5. **Require login with Cloudflare Access.** Access is a login gate at Cloudflare that checks who someone is before any request reaches your server. Do this before sharing the URL, because the app is open to anyone until it's in place. In Zero Trust, go to Access > Applications and add an application:
   - Type: Self-hosted. Hostname: `app.<yourdomain>`.
   - Policy: Allow, Include, Emails, then list your staff's email addresses. Everyone else is blocked by default.
   - Login method: One-time PIN, so staff get a code by email and need no account.

   See [Create an Access application](https://developers.cloudflare.com/learning-paths/clientless-access/access-application/create-access-app/).

**Test environment (optional):** Sales Intellect does not offer testing or preproduction environment, only a 30-day trial account. If you have one, you can run a second copy of the application, on a separate server. Give it its own `.env` and that account's token, and set `APP_ENV=production` on the live/production server to see the red production banner.

**Updating:** after merging changes into `main`, SSH into the server as `ec2-user` and run `cd /home/ec2-user/app && ./deploy/update.sh`. The script expects the app to be in exactly that folder.

## Contributions

1. Open an [issue](https://github.com/Tonyaradzwa/sales-intellect-ai-wrapper/issues) describing the bug or idea.
2. Fork the repo and create a branch.
3. Make your change and run the tests: `pip install -r requirements-dev.txt && SI_API_TOKEN=dummy pytest`. The dummy token is only there so the server module can load; the tests never call the real API.
4. Open a pull request into `main` (e.g. "Fixes #12").

Never commit `.env` or real keys. Planned work is listed in the TODO section of [LOGGING.md](LOGGING.md).
