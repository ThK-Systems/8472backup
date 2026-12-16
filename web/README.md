# 8472backup Website

Statische, responsive Website auf Grundlage der englischen Projektdokumentation
aus [ThK-Systems/8472backup/docs](https://github.com/ThK-Systems/8472backup/tree/master/docs).
HTML, CSS und ein kleines JavaScript für die Kapitelnavigation. Keine Build-Schritte,
externen Schriftarten, CDNs oder Laufzeitabhängigkeiten im Browser.

## Lokal mit Docker starten

```console
cd ~/8472backup/web/builder
docker compose -p backup8472-website up --build -d
```

Öffnen: <http://localhost:80>

Beenden:

```console
docker compose -p backup8472-website down
```

Nach Inhaltsänderungen denselben Startbefehl mit `--build` erneut ausführen.
Der aktuelle Build liefert `web/content/` statisch über nginx aus. Der
Container enthält diesen Inhalt und `builder/nginx.conf`.

## Betrieb hinter nginx

Die mitgelieferte Konfiguration setzt voraus, dass der vorgeschaltete nginx direkt
auf demselben Host läuft. Der Website-Container veröffentlicht HTTP ausschließlich
auf `127.0.0.1:8210`. Die neue Reverse-Proxy-Konfiguration lauscht ausschließlich
auf HTTPS-Port 443; der interne Upstream bleibt HTTP.

Die vollständige Konfiguration steht in
[nginx-reverse-proxy.conf](samples/nginx-reverse-proxy.conf).
Sie ist für 8472backup.org und www.8472backup.org vorbereitet. Domain und
Zertifikatspfade an Deine Installation anpassen. Das Zertifikat muss die
verwendeten Domainnamen abdecken. Es gibt keinen HTTP-Listener und keine
Port-80-Weiterleitung. Die Website wird im Wurzelpfad ausgeliefert.
Der Listener nutzt ausschließlich IPv4 und kein PROXY protocol. TLS-Protokolle
und weitere zentrale Härtungsvorgaben werden aus der Host-nginx-Konfiguration
übernommen; der vHost setzt dafür keine eigenen Werte.

Läuft auch der Reverse Proxy in Docker, müssen beide Container in dasselbe
Docker-Netzwerk eingebunden werden. Dann im Proxy
`proxy_pass http://website:80;` verwenden und die `ports`-Freigabe der Website
entfernen. `127.0.0.1` im Proxy-Container bezeichnet den Proxy-Container selbst.
Bei einem Proxy auf einem anderen Host die Portbindung gezielt an dessen
erreichbare Hostadresse anpassen.

## Dateien und Inhalt

- `content/index.html`: Übersicht und vollständige Inhalte aus `docs/index.rst`.
- `content/license.html`, `content/LICENSE`: vollständige Projektlizenz.
- `content/assets/`: lokales Logo, Illustrationen, CSS, JavaScript und Favicon.
- `builder/image-prompts/`: interne Vorlagen zur Bearbeitung der Illustrationen.
- `builder/nginx.conf`: statische Auslieferung, echte 404-Antworten für unbekannte Pfade.

Die englische Sprache der Dokumentation bleibt erhalten. Gestaltung, Einleitung
und kurze Zusammenfassungen sind für die Website ergänzt. Die ursprüngliche
Motivation steht im aufklappbaren Abschnitt „Why 8472backup exists“.
Entwicklungsstatus und die Abhängigkeit des Schutzes von einem kontrollierten
Backup-Server sind ausdrücklich enthalten.

Quellstand: `d3323750eece091def86c0e3d3dc0363677d6286`, abgerufen am 11.12.2026.
Texte, Logo, Diagramme und Lizenz stammen aus diesem Stand des öffentlichen
Repositories. Die Dateien werden bewusst nicht automatisch synchronisiert.

Das Dockerfile nutzt das offizielle Image [`nginx:stable-alpine`](https://hub.docker.com/_/nginx).
Die Proxy-Konfiguration folgt der [nginx-Dokumentation](https://nginx.org/en/docs/http/ngx_http_proxy_module.html#proxy_pass).

Die Website liegt in Debian WSL unter `~/8472backup/web`. Git ignoriert
`/web/`. Der interne [Changelog](CHANGELOG.md) gruppiert die Änderungen nach Datum.

## Weitere Inhaltsquellen

Am 11.12.2026 wurden passende Inhalte von <https://www.8472backup.org/>
(Weiterleitung auf <https://www.thk-systems.net/8472backup/>) ergänzt.
Abgeglichen mit dem WSL-Source-Stand `93e270d`: Client-/Server-Konfiguration,
Backup- und Verschlüsselungslogik, Chunking, Kompression, Snapshot-Aufbewahrung,
systemd-Beispiel, Projektmetadaten und Lizenz. Alte Planungs-/Statusangaben,
unbelegte Leistungsvergleiche und angekündigte zusätzliche Plattformen wurden
nicht übernommen. Für technische Inhalte ist künftig [`docs/`](../docs/) die
Referenz. Die Website fasst diese Inhalte zusammen und verweist auf die
passenden Seiten auf Read the Docs.

## Veröffentlichtes Image starten

`samples/docker-compose.yml` verwendet das Registry-Image mit dem Tag `latest`.

```console
cd ~/8472backup/web
docker compose -f samples/docker-compose.yml up -d
```

nginx ist auf 127.0.0.1:8210 erreichbar; der vorgeschaltete Host-nginx leitet dorthin weiter.
Der Docker-Daemon des Zielhosts muss dem TLS-Zertifikat der Registry vertrauen.
