# Desplegament al VPS (Ubuntu 24.04)

Guia per fer córrer el bot de paper trading i el seu tauler web en un VPS amb Docker. El bot només usa l'API
pública de Kraken: **no cal cap clau de Kraken** al servidor.

Totes les ordres s'executen al VPS, per SSH, amb un usuari amb `sudo` (no com a `root`).

---

## 1. Preparar el servidor

```bash
sudo apt update && sudo apt full-upgrade -y
sudo apt install -y git ufw unattended-upgrades
sudo dpkg-reconfigure -plow unattended-upgrades   # actualitzacions de seguretat automàtiques

# Tallafoc: només SSH (el pas 7 obre el 80 i el 443 si publiques el tauler amb HTTPS)
sudo ufw allow OpenSSH
sudo ufw enable

# Rellotge sincronitzat: el bot treballa amb espelmes en UTC
timedatectl            # ha de dir "System clock synchronized: yes"
```

## 2. Instal·lar Docker

Repositori oficial de Docker (inclou Docker Compose v2):

```bash
sudo install -m 0755 -d /etc/apt/keyrings
sudo curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
sudo chmod a+r /etc/apt/keyrings/docker.asc
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] \
https://download.docker.com/linux/ubuntu $(. /etc/os-release && echo "$VERSION_CODENAME") stable" \
  | sudo tee /etc/apt/sources.list.d/docker.list > /dev/null
sudo apt update
sudo apt install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin

docker compose version   # cal v2.24 o més nova
```

Per usar `docker` sense `sudo`, afegeix el teu usuari al grup `docker` i torna a entrar per SSH.
Tingues en compte que pertànyer a aquest grup equival a tenir permisos d'administrador.

```bash
sudo usermod -aG docker $USER
```

## 3. Descarregar el projecte

```bash
cd ~
git clone https://github.com/xavierfapa/investing-bot.git
cd investing-bot
```

Si el repositori és privat, GitHub et demanarà credencials: fes servir un *fine-grained personal
access token* amb accés de només lectura a aquest repositori, o una *deploy key* SSH.

## 4. Configurar

```bash
cp config/config.example.yaml config/config.yaml
nano config/config.yaml          # revisa estratègia, capital i risc

cp .env.example .env
chmod 600 .env
echo "BOT_UID=$(id -u)" >> .env  # el contenidor escriu a data/ amb el teu usuari
echo "BOT_GID=$(id -g)" >> .env
mkdir -p data
```

### Contrasenya del tauler (obligatòria)

El tauler no arrenca sense `DASHBOARD_PASSWORD` (mínim 12 caràcters). Genera'n una i desa-la al
teu gestor de contrasenyes:

```bash
PW=$(openssl rand -base64 24); echo "$PW"
sed -i "s|^DASHBOARD_PASSWORD=.*|DASHBOARD_PASSWORD=$PW|" .env
```

### Telegram (opcional, recomanat)

1. A Telegram, parla amb **@BotFather**, envia `/newbot` i guarda el *token*.
2. Escriu qualsevol missatge al teu bot nou.
3. Obre `https://api.telegram.org/bot<TOKEN>/getUpdates` al navegador i copia el número de
   `"chat":{"id": ...}`.
4. Posa'ls a `.env` (`TELEGRAM_BOT_TOKEN=...` i `TELEGRAM_CHAT_ID=...`) i activa
   `notifications.telegram.enabled: true` a `config/config.yaml`.

Rebràs avisos quan salti el límit diari, quan salti el kill switch, quan el procés s'aturi i
quan hi hagi errors repetits. Les operacions no s'avisen.

## 5. Construir i inicialitzar

```bash
docker compose build
docker compose run --rm bot check-config     # valida el YAML
docker compose run --rm bot pairs            # metadades de Kraken (mínims d'ordre)
docker compose run --rm bot fetch-recent     # últimes 720 espelmes
docker compose run --rm bot notify-test      # si has configurat Telegram
```

### Històric per a backtests (opcional)

El bot en viu no el necessita. Per fer backtests al VPS:

- **Copiar-lo del teu ordinador**, si ja el tens:
  `scp data/market.sqlite usuari@vps:~/investing-bot/data/` (amb el bot aturat).
- **Descarregar-lo al VPS**, en segon pla (triga hores i es pot reprendre):

  ```bash
  docker compose run -d --name investbot-backfill bot backfill-trades
  docker logs -f investbot-backfill
  ```

## 6. Arrencar el bot

```bash
docker compose up -d               # el bot i el tauler
docker compose ps                  # STATUS ha de passar a "healthy" en uns 3 minuts
docker compose logs -f bot         # Ctrl+C per sortir; el bot continua
docker compose run --rm bot status
```

El primer cop, el bot registra l'última espelma tancada i comença a operar a partir de la següent
(com a molt, 4 hores després).

El contenidor es reinicia sol si el procés falla o si el servidor es reinicia
(`restart: unless-stopped`).

## 7. Tauler web

El servei `dashboard` (Streamlit) llegeix el registre en mode només lectura i mostra l'equity, el
drawdown, les mètriques, les posicions obertes, l'historial d'operacions (amb l'estratègia que les va
generar), els esdeveniments de risc i la comparació amb buy & hold. Demana la contrasenya de
`DASHBOARD_PASSWORD` i s'actualitza sol cada minut.

Per seguretat només escolta a `127.0.0.1:8501` del VPS: no és accessible des de fora fins que
triïs una d'aquestes dues opcions.

### Opció A: túnel SSH (sense obrir cap port)

Des del teu ordinador:

```bash
ssh -N -L 8501:localhost:8501 usuari@vps
```

i obre <http://localhost:8501>. És l'opció més segura: el tauler mai no queda exposat a internet.

### Opció B: domini amb HTTPS (Caddy)

Necessites un domini o subdomini amb un registre DNS `A` que apunti a la IP del VPS.

```bash
sed -i "s|^DASHBOARD_DOMAIN=.*|DASHBOARD_DOMAIN=tauler.elteudomini.com|" .env
sudo ufw allow 80/tcp              # Let's Encrypt valida el domini pel port 80
sudo ufw allow 443/tcp
docker compose --profile https up -d
docker compose logs -f caddy       # "certificate obtained successfully"
```

Obre `https://tauler.elteudomini.com`. Caddy obté i renova el certificat sol, redirigeix HTTP a
HTTPS i afegeix capçaleres de seguretat (`deploy/Caddyfile`). A partir d'ara, arrenca i actualitza
sempre amb `--profile https` perquè Caddy també es mantingui.

> **Atenció: Docker se salta `ufw`.** Els ports publicats per Docker obren regles d'`iptables` pròpies,
> de manera que `ufw deny` no els bloqueja. Per això el tauler només es publica a `127.0.0.1` i
> l'únic port públic és el de Caddy. No canviïs `127.0.0.1:8501:8501` per `8501:8501`.

## 8. Operació diària

| Què | Ordre |
|---|---|
| Estat del compte | `docker compose run --rm bot status` |
| Estat del risc | `docker compose run --rm bot risk-status` |
| Reactivar després del kill switch | `docker compose run --rm bot reactivate --yes` |
| Logs | `docker compose logs --tail 200 bot` o `data/logs/investbot.jsonl` |
| Backtest | `docker compose run --rm bot backtest` (informe a `data/reports/`) |
| Logs del tauler | `docker compose logs --tail 200 dashboard` |
| Aturar / tornar a arrencar | `docker compose stop` / `docker compose start` |

**No executis `docker compose run --rm bot paper`**: arrencaria un segon bot sobre el mateix registre.
El bot en viu és només el servei `bot` (`docker compose up -d`).

Per descarregar un informe al teu ordinador:
`scp -r usuari@vps:~/investing-bot/data/reports/<carpeta> .`

## 9. Actualitzar el codi

```bash
cd ~/investing-bot
git pull
docker compose up -d --build             # afegeix --profile https si fas servir Caddy
```

El registre (`data/ledger.sqlite`), l'estat del risc i les dades es conserven: el bot reconstrueix
la cartera en arrencar.

## 10. Còpies de seguretat

`investbot backup` fa una còpia consistent de les bases de dades mentre el bot funciona i conserva
les 14 últimes a `data/backups/`. Programa-la cada dia a les 03:00 UTC:

```bash
crontab -e
# afegeix aquesta línia:
0 3 * * * cd $HOME/investing-bot && docker compose exec -T bot investbot backup >> data/logs/backup.log 2>&1
```

Copia-les fora del servidor de tant en tant (des del teu ordinador):
`scp -r usuari@vps:~/investing-bot/data/backups ./backups-vps`

## 11. Començar un compte nou

El compte guarda el capital inicial del primer arrencada. Per tornar a començar de zero:

```bash
docker compose stop
docker compose run --rm bot backup             # per si de cas
rm data/ledger.sqlite* data/risk_state.json
docker compose start
```

## Seguretat del contenidor

- El bot no té cap clau de Kraken i no pot enviar ordres reals.
- S'executa amb un usuari sense privilegis, el sistema de fitxers de la imatge és de només lectura
  (només `data/` i `/tmp` són escrivibles), sense *capabilities* i amb un límit de 512 MB de memòria.
- `.env` (secrets de Telegram i contrasenya del tauler) té permisos `600` i no es copia a la imatge.
- El tauler té el mateix enduriment (768 MB), obre la base de dades en mode només lectura, compara la
  contrasenya en temps constant i fa esperar 1,5 s després de cada intent fallit.
- Els logs de Docker es limiten a 3 × 10 MB.

## Resolució de problemes

| Símptoma | Causa probable |
|---|---|
| `Permission denied` a `data/` | `BOT_UID`/`BOT_GID` de `.env` no coincideixen amb el propietari de `data/`: `sudo chown -R $(id -u):$(id -g) data` i `docker compose up -d --build` |
| Contenidor `unhealthy` | El bot no ha escrit cap *heartbeat* en més de ~7 minuts: mira `docker compose logs bot`. Docker no el reinicia sol en aquest cas; `docker compose restart bot` |
| `Config file ... not found` | Falta `config/config.yaml` |
| El tauler es reinicia en bucle | Falta `DASHBOARD_PASSWORD` a `.env` o és massa curta: `docker compose logs dashboard` |
| Caddy no obté el certificat | El DNS encara no apunta al VPS, o els ports 80/443 no són oberts a `ufw` ni al tallafoc del proveïdor |
| Avisos d'error a Telegram | Kraken no respon: el bot ho torna a provar sol i avisa quan es recupera |
