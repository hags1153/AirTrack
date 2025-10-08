# AirTrack Deployment Guide

This walkthrough explains how to run the AirTrack server on a public host and serve it on **air-track.net** behind a production web server. The steps target an Ubuntu 22.04+ VPS, but the same ideas apply to other Linux distributions.

## 1. Prepare the server

1. Provision a VM or VPS with a public IPv4 address (and IPv6 if available).
2. Update the machine and install base packages:

   ```bash
   sudo apt update && sudo apt upgrade
   sudo apt install python3.11 python3.11-venv python3-pip git nginx certbot python3-certbot-nginx
   ```
3. (Optional) Create a dedicated user:

   ```bash
   sudo adduser --disabled-password --gecos "AirTrack" airtrack
   sudo usermod -aG sudo airtrack
   ```

## 2. Install AirTrack

1. Clone the repository onto the server (as the deployment user, e.g. `airtrack`):

   ```bash
   cd /opt
   sudo git clone https://github.com/hags1134/AirTrack.git
   sudo chown -R airtrack:airtrack AirTrack
   cd AirTrack
   ```

2. Create a Python virtual environment and install dependencies:

   ```bash
   python3.11 -m venv venv
   source venv/bin/activate
   pip install --upgrade pip
   pip install -r requirements.txt
   ```

3. Confirm the app starts:

   ```bash
   venv/bin/gunicorn --bind 0.0.0.0:8000 scripts.flight_server:app
   ```

   Visit `http://SERVER_IP:8000/` temporarily to confirm AirTrack responds, then stop Gunicorn (`Ctrl+C`).

## 3. Create a systemd service

1. Copy the example unit file (adjust paths if you cloned elsewhere):

   ```bash
   sudo tee /etc/systemd/system/airtrack.service >/dev/null <<'EOF'
   [Unit]
   Description=AirTrack Flight Tracker
   After=network.target

   [Service]
   User=airtrack
   Group=airtrack
   WorkingDirectory=/opt/AirTrack
   Environment="PATH=/opt/AirTrack/venv/bin"
   ExecStart=/opt/AirTrack/venv/bin/gunicorn --workers 3 --bind unix:/opt/AirTrack/airtrack.sock scripts.flight_server:app
   Restart=on-failure

   [Install]
   WantedBy=multi-user.target
   EOF
   ```

2. Enable and start the service:

   ```bash
   sudo systemctl daemon-reload
   sudo systemctl enable --now airtrack
   sudo systemctl status airtrack
   ```

   The service listens on `/opt/AirTrack/airtrack.sock`.

## 4. Configure Nginx as a reverse proxy

1. Create an Nginx server block for `air-track.net` (replace with your preferred redirects/subdomains):

   ```bash
   sudo tee /etc/nginx/sites-available/air-track.net >/dev/null <<'EOF'
   server {
       listen 80;
       listen [::]:80;
       server_name air-track.net www.air-track.net;

       location / {
           include proxy_params;
           proxy_pass http://unix:/opt/AirTrack/airtrack.sock;
       }
   }
   EOF
   ```

2. Enable the site and reload Nginx:

   ```bash
   sudo ln -s /etc/nginx/sites-available/air-track.net /etc/nginx/sites-enabled/
   sudo nginx -t
   sudo systemctl reload nginx
   ```

## 5. Obtain HTTPS certificates

When DNS is live (see section 6), run Certbot to secure the site:

```bash
sudo certbot --nginx -d air-track.net -d www.air-track.net
```

Certbot edits the Nginx block and installs a cron timer for automatic renewals. Confirm renewal with `sudo certbot renew --dry-run`.

## 6. Domain-side actions

1. In your domain registrar’s DNS console, create the following records:

   | Name | Type | Value            | TTL |
   |------|------|------------------|-----|
   | @    | A    | `<SERVER IPv4>`  | 5m  |
   | @    | AAAA | `<SERVER IPv6>` *(optional)* | 5m |
   | www  | CNAME | `air-track.net` | 5m |

2. If you use a CDN (Cloudflare, etc.), ensure HTTP proxying is compatible with WebSockets and long-lived HTTP requests. Otherwise leave the records as “DNS only”.
3. Allow inbound TCP 80/443 in the server firewall/security group.
4. Wait for DNS propagation (usually a few minutes) before running Certbot or Nginx reloads that reference the domain.

## 7. Ongoing maintenance

- To deploy updates: `cd /opt/AirTrack && git pull && source venv/bin/activate && pip install -r requirements.txt && sudo systemctl restart airtrack`.
- Monitor logs:

  ```bash
  sudo journalctl -u airtrack -f
  sudo tail -f /var/log/nginx/access.log /var/log/nginx/error.log
  ```
- Back up `config/settings.yaml` and any data files you modify; they hold your location and radius defaults.

That’s it—AirTrack will now be reachable at **https://air-track.net** once DNS is pointing to the server and the service is running.
