# hai-proxy

A small REST API for an HAI / Leviton Omni panel, built on the `hai` client of the [HAI Omni library](https://github.com/ylukin/hai-omni-communication-library). It exposes the panel's units (lights, switches) and zones, and is used by the [HAI Omni integration](https://github.com/ylukin/hass/tree/master/custom_components/hai) for [Home Assistant](https://www.home-assistant.io).

Every request except `GET /healthz` needs an API token (`Authorization: Bearer <token>`).

## Quick start

1. **Panel configuration.** Create `config/hai.conf` (see `hai.conf.sample` in the HAI Omni library). It holds the panel's encryption key, so only the container user (uid 10001) should be able to read it:

   ```bash
   mkdir -p config && cp /path/to/hai.conf config/
   sudo chown 10001:10001 config/hai.conf && sudo chmod 0400 config/hai.conf
   ```

2. **API token.** Generate a random token and store it as a Docker secret:

   ```bash
   mkdir -p secrets && chmod 0700 secrets
   python3 -c 'import secrets; print(secrets.token_urlsafe(32))' > secrets/hai_proxy_token
   sudo chown 10001:10001 secrets/hai_proxy_token && sudo chmod 0400 secrets/hai_proxy_token
   ```

   The file may list several tokens, one per line (blank lines and `#` comments are ignored). Each token must be at least 32 characters long. To rotate a token, add the new one, update Home Assistant, then remove the old one and restart the container. hai-proxy does not start without a valid token file.

3. **Build and run.** The image compiles `hai` from source (pinned by `HAI_LIB_COMMIT` in the `Dockerfile`), so it builds the same way on any architecture:

   ```bash
   docker compose build        # on the Docker host
   docker compose up -d
   ```

   On a Mac with [Finch](https://github.com/runfinch/finch):

   ```bash
   finch build -t hai-proxy:latest .
   finch compose up -d
   ```

4. **Home Assistant.** Add the *HAI Omni* integration and enter the host and the token. If the integration was set up before hai-proxy required a token, Home Assistant asks for the token in a re-authentication prompt.

Set `VIRTUAL_HOST` in `docker-compose.yml` to the name that [nginx-proxy](https://github.com/nginx-proxy/nginx-proxy) should serve. TLS is terminated by nginx-proxy; the container itself speaks plain HTTP on port 7881 and must only be reachable through it (or through a private Docker network).

## Upgrading

Each build is tagged with its build date (`hai-proxy:YYYYMMDD`) and as `hai-proxy:latest`, which `docker-compose.yml` runs. Before building, keep the running image as `hai-proxy:previous` so you can roll back to it:

```bash
cd ~/container/hai-proxy          # wherever docker-compose.yml lives
git pull                          # or copy the new source over

# 1. Keep the current image as the rollback target.
sudo docker tag hai-proxy:latest hai-proxy:previous

# 2. Build the new image, tagged with today's date and as latest.
sudo docker build -t hai-proxy:$(date +%Y%m%d) -t hai-proxy:latest .

# 3. Recreate the container from the new image.
sudo docker compose up -d

# 4. Check that it started and answers.
sudo docker compose ps
sudo docker logs --tail 20 hai-proxy
```

`sudo docker image ls hai-proxy` should then show `latest` and today's date on the new image ID, and `previous` plus the earlier date tag on the old one. The image that was `previous` before loses that tag. If no date tag is left on it, it shows as `<none>`; remove such images with `sudo docker image prune`.

To roll back, point `latest` at the previous image again and recreate the container without building:

```bash
sudo docker tag hai-proxy:previous hai-proxy:latest
sudo docker compose up -d --no-build
```

Old date tags can be removed with `sudo docker rmi hai-proxy:YYYYMMDD` once you no longer need them. Docker refuses to remove an image a container is using.

## API

All responses are JSON. Errors are `{"error": "<message>"}`.

| Request | Response |
|---|---|
| `GET /healthz` | `200 {"status": "ok"}`. No token needed; does not contact the panel. |
| `GET /api/light/<unit>` | `200 {"unit_id", "name", "brightness_level", "status_text", "is_on"}`. `brightness_level` is the raw Omni unit status: 0 off, 1 on, 100–200 for level 0–100 %. |
| `PUT /api/light/<unit>` | Body: `{"is_on": bool}` and/or `{"brightness_level": 0-100}`. `is_on: false` turns the unit off; a level sets the level; `is_on: true` alone turns it on. `200 {"unit_id", "is_on", ["brightness_level"]}`. |
| `GET /api/zone/<zone>` | `200 {"zone_id", "name", "zone_status", "zone_latch_status", "zone_arm_status", "zone_trouble"}` |
| `GET /api/temp/<zone>` | `200 {"zone_id", "name", "temperature_f", "temperature_c"}` for a temperature zone or thermostat. `temperature_f` is whole degrees, `temperature_c` has 0.5° steps. Humidity sensors use the same format: `temperature_f` 0–100 means 0–100 % relative humidity. `404` if the number reports no temperature. |

Status codes: `400` invalid body, `401` missing or invalid token, `404` no such named unit or zone, `413` body over 1 KB, `502` panel error, `503` panel busy, `504` panel timeout.

Only units and zones that are named in the panel are served; temperatures are served for any zone or thermostat that reports one. The list of named units and zones is cached for an hour (`HAI_ENTITY_CACHE_TTL`).

## Configuration

| Variable | Default | |
|---|---|---|
| `HAI_PROXY_TOKEN_FILE` | `/run/secrets/hai_proxy_token` | API tokens, one per line |
| `HAI_CONF` | `/etc/hai-proxy/hai.conf` | `hai` configuration file |
| `HAI_TIMEOUT` | `10` | Seconds a `hai` command may take |
| `HAI_ENTITY_CACHE_TTL` | `3600` | Seconds to cache the list of named units and zones |
| `HAI_PROXY_LOG_LEVEL` | `INFO` | |
| `HAI_PROXY_LOG_FILE` | *(none)* | Also log to this file (must be writable by uid 10001) |

Logs go to the container's standard output (`docker logs hai-proxy`). Failed authentication attempts are logged with the client address.

## Development

```bash
pip install -r requirements.txt pytest
python -m pytest tests
```

`requirements.txt` is generated with hashes from `requirements.in`:

```bash
uv pip compile --python-version 3.14 --generate-hashes requirements.in -o requirements.txt
```
