# Render payment and delivery service

## Render service

Create a Python web service from this repository:
- Branch: `dugh/render-production`
- Root directory: `render`
- Build command: `pip install -r requirements.txt`
- Start command: `python server.py`
- Plan: Starter ($7/month)
- Attach a 1 GB persistent disk mounted at `/var/data` ($0.25/month)
- Health check: `/healthz`

The database and paid guide files must live on the persistent disk. Do not accept payments before the disk is attached and initialized.

## Render environment variables

Set these in the Render dashboard. Never commit them or share them in chat.

- `PUBLIC_BASE_URL`: the Render service URL, beginning with `https://`
- `SITE_ORIGINS`: `https://thedigitalguide101.com,https://www.thedigitalguide101.com`
- `DATA_DIR`: `/var/data`
- `PAYPAL_CLIENT_ID`: Live REST app client ID
- `PAYPAL_CLIENT_SECRET`: Live REST app secret
- `PAYPAL_MERCHANT_ID`: The merchant ID for the PayPal Business account receiving payments
- `DELIVERY_SECRET_KEY`: random secret of at least 32 characters
- `ADMIN_UPLOAD_KEY`: separate random secret for the manual upload page
- `SMTP_HOST`: `smtp.gmail.com`
- `SMTP_PORT`: `465`
- `SMTP_USER`: Gmail account authorized to send delivery mail
- `SMTP_PASSWORD`: Gmail app password
- `MAIL_FROM`: approved sender address, for example `The Digital Guide 101 <thedigitalguide1011@gmail.com>`

For PayPal, use the live REST app. Sandbox credentials will not work with this service. Do not use a client secret or app password in the browser.

## Add product files

After the service is deployed and the disk is mounted, open `/admin` on the service URL. Enter the Render `ADMIN_UPLOAD_KEY`, select the product, and upload its deliverable file(s). Accepted file types: PDF, XLSX, XLS, HTML, ZIP and CSV; max 100 MB per file.

The server will refuse checkout for any product with no uploaded asset. A product can have multiple files, such as a guide and spreadsheet. Products marked disabled in `server.py` remain unavailable until intentionally enabled.

## Website checkout

The current GitHub Pages website is configured for demo checkout. Keep it that way until the live PayPal app, delivery files, Gmail sender and persistent disk are configured. Then change the checkout configuration in the website to the Render API endpoint and allow the Render origin in the checkout code. Do not switch the website to live checkout while any required product is missing its deliverable.

## Important

- Payment is captured and verified server-side with PayPal.
- Download links expire after seven days and only work for completed, verified payments.
- SMTP failures leave the verified download links available on the purchase confirmation page; the buyer can retry the page.
- Keep the Render disk attached to the same service. This SQLite setup is for a single Render instance.
- Render Starter + 1 GB disk starts at about $7.25/month before any usage beyond the workspace allowance.
