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
      # - XMPP_HOST=xmpp.example.com # optional; bypasses DNS service discovery
      # - XMPP_PORT=5222 # optional with XMPP_HOST; defaults to 5222
      # - BOT_ICON=icon.png # optional profile image inside /app/data
      - HTTPRINT_HOST=http://httprint.example.com:7777 # optional; defaults to http://httprint:7777
      - LOG_LEVEL=DEBUG  # optional; defaults to INFO
    volumes:
      - httprint_xmpp_data:/app/data
    restart: unless-stopped
volumes:
  httprint_xmpp_data:
```

* `XMPP_JID` and `XMPP_PASSWORD` are the credentials for the bot's XMPP account.
* `XMPP_HOST` optionally selects an XMPP server directly instead of DNS service discovery. `XMPP_PORT` selects its port and defaults to `5222`; it requires `XMPP_HOST`. The same address is used after a disconnect. If both are omitted, normal DNS discovery is used.
* `BOT_ICON` optionally names an image inside the OMEMO data directory (`app/data` by default, or `OMEMO_DATA_DIR`). Absolute paths and symlinks must resolve inside that directory. If omitted, `icon.png` is used when present; otherwise the existing avatar is preserved. Restart the bot after changing the image.
* `HTTPRINT_HOST` is your httprint server's URI/URL. If run in the same docker-compose stack, name your httprint service `httprint` and omit this env var.


This implementation currently supports legacy OMEMO (`eu.siacs.conversations.axolotl`) and XEP-0454 encrypted media (`aesgcm://`). OMEMO 2 (`urn:xmpp:omemo:2`) is not supported by the current Slixmpp OMEMO plugin.

Send an attachment using XEP-0066, a direct URL, or an encrypted XEP-0454 link using an XMPP client that supports OMEMO. Optionally add print options on a second message-body line:

* `single` or `one`: one-sided
* `long`, `2l`, `2long`, `twol`, `duplex`, or `two`: two-sided, long edge
* `short`, `2s`, `2short`, or `twos`: two-sided, short edge
* `a3`, `a4`, or `a5`: paper size
* `mono`, `gray`, `black`, or `bw`: monochrome
* `color`, `col`, `rgb`, or `cmyk`: color
* A number: number of copies

Files larger than 50 MiB are rejected. XEP-0454 downloads must be available over HTTPS. Download links must resolve only to public IP addresses, and HTTP redirects are not followed.
  

# License and copyright

Copyright 2026 itec <itec@ventuordici.org>

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.

Printer icon created by Good Ware - Flaticon
