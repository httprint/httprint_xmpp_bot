# HTTPrint XMPP Bot

XMPP bot for uploading file attachments to an HTTPrint server.

## How to

### Docker

Add the following service to your `docker-compose.yml` file:

```yaml
  httprint_xmpp_bot:
    build: .
    container_name: httprint_xmpp_bot  # optional
    environment:
      - XMPP_JID=bot@example.com # required XMPP account JID
      - XMPP_PASSWORD=secret # required XMPP account password
      - HTTPRINT_HOST=http://httprint.example.com:7777 # optional; defaults to http://httprint:7777
      - LOG_LEVEL=DEBUG  # optional; defaults to INFO
    volumes:
      - httprint_xmpp_data:/app/data
    restart: unless-stopped
volumes:
  httprint_xmpp_data:
```

* `XMPP_JID` and `XMPP_PASSWORD` are the credentials for the bot's XMPP account.
* `HTTPRINT_HOST` is your httprint server's URI/URL. If run in the same docker-compose stack, name your httprint service `httprint` and omit this env var.

The bot accepts direct messages containing an XEP-0066 attachment or a direct URL, regardless of file extension. Plain attachments and URLs are not end-to-end encrypted; use an OMEMO-encrypted XEP-0454 link when confidentiality is required. All OMEMO state, including the bot's private identity key, prekeys, ratchet sessions, trust decisions, and device lists, is stored in `app/data/omemo.json` (inside the container: `/app/data/omemo.json`). Keep this file persistent and do not restore an older copy over newer data. Existing `omemo-keys.json` and `omemo-devices.json` files are merged into `omemo.json` on startup, verified, and then removed; conflicting entries stop startup without deleting the source files. If the current store is still at `data/omemo/omemo.json`, stop the bot and move it to `app/data/omemo.json` before starting it; do not overwrite another store without determining which is current. The older `app/omemo/` directory uses a different storage format and is not imported automatically. After XMPP connects, the bot logs a grouped SHA-256 fingerprint of its public OMEMO identity key; the private key is never logged. Newly seen devices use Blind Trust Before Verification (TOFU), while previously distrusted devices are never automatically trusted; verify contacts through a trusted channel when possible.

After an XMPP disconnection, the bot schedules a new connection after five seconds. Slixmpp retries failed connection attempts with increasing delays (up to five minutes). Authentication errors still require valid credentials.

This implementation currently supports legacy OMEMO (`eu.siacs.conversations.axolotl`) and XEP-0454 encrypted media (`aesgcm://`). OMEMO 2 (`urn:xmpp:omemo:2`) is not supported by the current Slixmpp OMEMO plugin.

Send an attachment using XEP-0066, a direct URL, or an encrypted XEP-0454 link using an XMPP client that supports OMEMO. Optionally add print options on a second message-body line:

* `single` or `one`: one-sided
* `long`, `duplex`, or `two`: two-sided, long edge
* `short`: two-sided, short edge
* `a3`, `a4`, or `a5`: paper size
* `mono` or `bw`: monochrome
* `color`: color
* A number: number of copies

Files larger than 50 MiB are rejected. XEP-0454 downloads must be available over HTTPS. Download links must resolve only to public IP addresses, and HTTP redirects are not followed.
  

# License and copyright

Copyright 2023 itec <itec@ventuordici.org>

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.

Printer icon created by Good Ware - Flaticon
