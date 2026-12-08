# investbot

Bot de paper trading per a cripto amb dades reals de l'API **pública** de Kraken.
Fase 1: cap clau privada, cap ordre real. Totes les operacions són simulades.

## Instal·lació

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -e ".[dev]"
copy config\config.example.yaml config\config.yaml
```

## Ordres

| Ordre | Què fa |
|---|---|
| `investbot check-config` | Valida el YAML i mostra la configuració efectiva |
| `investbot strategies` | Llista les estratègies registrades i els seus paràmetres |
| `investbot pairs` | Metadades de Kraken dels parells (ordre mínima, precisió); les desa per treballar sense xarxa |
| `investbot fetch-recent` | Descarrega les últimes 720 espelmes tancades (OHLC) |
| `investbot backfill-trades` | Reconstrueix l'històric a partir dels trades públics. Lent però reprenible |
| `investbot import-csv FITXER --pair BTC/EUR` | Importa un fitxer OHLCVT de Kraken |
| `investbot data-status --gaps` | Cobertura de dades i forats |
| `investbot backtest [--start AAAA-MM-DD] [--end ...]` | Backtest amb les dades desades; informe a `data/reports/` |
| `investbot paper [--cycles N]` | Bot de paper trading en viu (preus reals, ordres simulades) |
| `investbot status` | Compte de paper: equity, posicions, stops i últimes operacions |
| `investbot healthcheck` | Comprova que el bot en viu està actiu (el fa servir Docker) |
| `investbot backup` | Còpia consistent de les bases de dades, amb rotació |
| `investbot notify-test` | Envia un missatge de prova per Telegram |
| `investbot risk-status` | Estat del risc: kill switch, bloqueig diari, stops |
| `investbot reactivate --yes` | Reactiva el bot després d'una aturada per drawdown màxim |
| `investbot dashboard` | Tauler web (Streamlit) a <http://127.0.0.1:8501>; necessita `DASHBOARD_PASSWORD` |

## Dades històriques (4 anys)

L'endpoint OHLC de Kraken només retorna les últimes 720 espelmes (~120 dies a 4h). Per al backtest:

1. **Ràpid:** descarrega els fitxers *OHLCVT* del centre d'ajuda de Kraken
   ("Downloadable historical OHLCVT data") i importa `XBTEUR_240.csv` i `ETHEUR_240.csv`
   amb `import-csv`. Després, `backfill-trades` o `fetch-recent` per cobrir el tram
   que manqui fins avui.
2. **Automàtic:** `investbot backfill-trades` des de `backtest.start`. Amb ~1 crida/s,
   4 anys de BTC/EUR són diverses hores. Es pot interrompre i reprendre: el progrés
   es desa a `data/market.sqlite`.

Les dades es desen a `data/market.sqlite`. Només s'hi guarden espelmes **tancades**.

## Simulació d'execució

- Ordres a mercat: sempre comissió *taker* (0,40 %) en EUR i lliscament (5 pb) en contra.
- Quantitats arrodonides cap avall a la precisió de Kraken; es rebutgen ordres per sota de
  `ordermin` (quantitat) o `costmin` (import). Si no hi ha prou efectiu, la compra es redueix.
- Només llarg: no es pot vendre el que no es té.
- Cada ordre, execució i operació tancada porta el nom de l'estratègia i el motiu.
- El PnL de cada operació és net: inclou la comissió d'entrada i la de sortida.

## Backtest

- El senyal es calcula amb l'espelma ja tancada i s'executa a l'obertura de la següent: el backtest
  no pot fer servir informació del futur.
- L'estratègia veu com a màxim les últimes 720 espelmes, les mateixes que el bot en viu rep de Kraken,
  de manera que tots dos modes calculen els mateixos senyals.
- Les espelmes anteriors a `--start` serveixen només per escalfar les mitjanes.
- L'informe (`report.html`) compara l'estratègia amb un buy & hold dels mateixos parells, a parts iguals
  i amb les mateixes comissions, i inclou `summary.json`, `equity.csv`, `trades.csv`, `fills.csv`,
  `risk_events.csv` i `signals.csv`.

## Paper trading en viu

`investbot paper` es desperta cada `live.poll_interval_s` (60 s):

1. Llegeix el preu actual de cada parell (endpoint públic *Ticker*).
2. Revisa els stop-loss amb aquest preu, i els límits de risc amb la cartera valorada a aquest preu:
   el kill switch no espera al tancament de l'espelma.
3. Quan tanca una espelma de 4h, la llegeix (endpoint *OHLC*) i executa els mateixos passos que el
   backtest. Les ordres decidides s'executen al preu actual.
4. Desa les ordres pendents, l'última espelma processada i l'estat del risc.

Tot queda a `data/ledger.sqlite`: senyals, execucions, operacions tancades, ordres rebutjades,
esdeveniments de risc i valor de la cartera a cada tancament, sempre amb el nom de l'estratègia.

- **Primer arrencada:** només registra l'última espelma tancada i comença a operar a la següent.
- **Reinicis:** la cartera es reconstrueix a partir de les execucions del registre. Si el bot ha estat
  aturat, les espelmes perdudes es processen en ordre, com al backtest.
- **Capital:** el compte guarda el capital inicial del primer arrencada. Per començar un compte nou,
  atura el bot i esborra `data/ledger.sqlite` i `data/risk_state.json`.
- **Telegram** (`notifications.telegram.enabled: true` i les variables `TELEGRAM_BOT_TOKEN` i
  `TELEGRAM_CHAT_ID`): límit diari, kill switch, aturada del procés i errors repetits. Les operacions
  no s'avisen: es veuen al tauler.

## Gestió de risc

Totes les ordres passen pel gestor de risc (`risk:` al YAML):

- **Mida:** cada entrada és el `max_position_pct` (10 %) de l'equity actual; una posició per parell,
  com a molt `max_open_positions`.
- **Stop-loss:** un `stop_loss_pct` (8 %) per sota del preu d'entrada executat. Salta quan el mínim
  d'una espelma el toca i s'executa al nivell de l'stop, o a l'obertura si el preu ha obert per sota.
- **Límit diari:** si l'equity cau un `daily_loss_limit_pct` (3 %) respecte de l'inici del dia UTC,
  no s'obren posicions fins l'endemà. Avís per Telegram.
- **Drawdown màxim (kill switch):** si l'equity cau un `max_drawdown_pct` (20 %) des del màxim, el bot
  s'atura, tanca les posicions (`kill_switch_action`) i no torna a operar fins a `investbot reactivate --yes`.
  L'aturada es desa a `data/risk_state.json` i sobreviu als reinicis. Avís per Telegram.
- Les sortides mai es bloquegen.

## Afegir una estratègia

1. Crea `src/investbot/strategy/la_meva.py`.
2. Defineix una subclasse de `Strategy` amb `name`, `Params` i `on_candle()`, i decora-la amb `@register`.
3. Posa `strategy.name: la_meva` al YAML.

No cal tocar res més: el registre la descobreix sola, el YAML en valida els paràmetres,
i el nom de l'estratègia quedarà registrat a cada operació.

## Tauler web

```powershell
.venv\Scripts\python -m pip install -e ".[dashboard]"
$env:DASHBOARD_PASSWORD = "una-contrasenya-llarga"
investbot dashboard
```

Llegeix `data/ledger.sqlite` en mode només lectura (pot funcionar mentre el bot opera) i mostra:
estat del bot, equity i drawdown contra buy & hold, mètriques, posicions obertes amb distància al stop,
historial d'operacions filtrable i descarregable en CSV, senyals, rebuigs, esdeveniments de risc,
sessions i els informes de backtest. S'actualitza sol cada minut. Sense contrasenya (mínim 12
caràcters) no mostra res.

## Desplegament

`Dockerfile` i `docker-compose.yml` per fer córrer el bot en un VPS: usuari sense privilegis, imatge de
només lectura, reinici automàtic, healthcheck i dades persistents a `data/`. Les versions exactes de les
dependències són a `constraints.txt`. El tauler és un segon servei (`dashboard`), accessible per túnel SSH
o amb HTTPS automàtic via Caddy (`--profile https`). Guia pas a pas: [deploy/README-vps.md](deploy/README-vps.md).

## Full de ruta

1. ✅ Esquelet, configuració, client públic de Kraken, històric
2. ✅ Cartera, comissions i broker simulat
3. ✅ Gestor de risc (mida per operació, stop-loss, límit diari, drawdown màxim amb kill switch)
4. ✅ Motor de backtest + informe (vs. buy & hold)
5. ✅ Paper trading en viu + registre persistent (SQLite) + avisos per Telegram
6. ✅ Docker + desplegament al VPS (Ubuntu 24.04)
7. ✅ Tauler web (Streamlit) amb contrasenya, HTTPS amb Caddy
