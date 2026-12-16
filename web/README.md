# 8472backup Website

A static, responsive website based on the English project documentation from
[ThK-Systems/8472backup/docs](https://github.com/ThK-Systems/8472backup/tree/master/docs).
The site uses HTML, CSS, and a small, self-contained JavaScript file for chapter navigation.
It serves the source files directly and uses only local assets and system fonts.

## Run locally with Docker

```console
cd ~/8472backup/web/builder
docker compose -p backup8472-website up --build -d
```

Open <http://localhost:80> in your browser.

Stop the site with the following command.

```console
docker compose -p backup8472-website down
```

After changing the content, rerun the same start command with `--build`.
The current build uses nginx to serve `web/content/` as static files. The
container includes that content and `builder/nginx.conf`.

## Run behind nginx

The supplied configuration assumes that the nginx reverse proxy runs directly
on the same host. The website container exposes HTTP only on `127.0.0.1:8210`.
The reverse proxy listens exclusively for HTTPS on port 443 and connects to the
internal upstream over HTTP.

The full configuration is in
[nginx-reverse-proxy.conf](samples/nginx-reverse-proxy.conf).
It is set up for 8472backup.org and www.8472backup.org. Adjust the domain and
certificate paths for your installation. The certificate must cover the domain
names you use. The proxy serves the website at `/`.
The IPv4-only listener expects TLS directly, without a PROXY protocol
header. The virtual host inherits TLS protocol settings and other centrally
managed hardening settings from the host nginx configuration.

If the reverse proxy also runs in Docker, attach both containers to the same
Docker network. Use `proxy_pass http://website:80;` in the proxy and remove the
website's `ports` mapping. Inside the proxy container, `127.0.0.1` refers to the
proxy container itself. If the proxy runs on another host, bind the port to an
address on the website host that the proxy can reach.

## Files and content

- `content/index.html` contains the overview and full content from `docs/index.rst`.
- `content/license.html` and `content/LICENSE` contain the full project license.
- `content/assets/` contains the local logo, illustrations, CSS, JavaScript, and favicon.
- `builder/image-prompts/` contains internal templates for editing the illustrations.
- `builder/nginx.conf` serves static files and returns HTTP 404 for unknown paths.

The website presents the documentation in English and adds a layout, an
introduction, and short summaries. The collapsible section “Why 8472backup
exists” contains the original motivation. The site states the project's
development status and explains that protection depends on a controlled backup
server.

The text, logo, diagrams, and license came from public repository commit
`d3323750eece091def86c0e3d3dc0363677d6286`, retrieved on 11 December 2026. Updates
to these files are applied manually.

The Dockerfile uses the official [`nginx:stable-alpine`](https://hub.docker.com/_/nginx)
image. The proxy configuration follows the
[nginx documentation](https://nginx.org/en/docs/http/ngx_http_proxy_module.html#proxy_pass).

The website is located at `~/8472backup/web` in Debian WSL. Git ignores `/web/`.
The internal [changelog](CHANGELOG.md) groups changes by date.

## Additional content sources

On 11 December 2026, the site incorporated relevant material from
<https://www.8472backup.org/>, which redirects to
<https://www.thk-systems.net/8472backup/>. The material was checked against WSL
source revision `93e270d` for client and server configuration, backup and
encryption logic, chunking, compression, snapshot retention, the systemd example,
project metadata, and the license. The selection excluded outdated planning and
status information, unsubstantiated performance comparisons, and announced support
for additional platforms. Going forward, [`docs/`](../docs/) is the reference for
technical content. The website summarizes that content and links to the relevant
pages on Read the Docs.

## Run the published image

`samples/docker-compose.yml` uses the registry image tagged `latest`.

```console
cd ~/8472backup/web
docker compose -f samples/docker-compose.yml up -d
```

nginx is reachable at 127.0.0.1:8210. The host nginx reverse proxy forwards
requests to that address. The target host's Docker daemon must trust the
registry's TLS certificate.
