# investbot

Bot de paper trading per a cripto amb dades reals de l'API **pública** de Kraken.
Fase 1: cap clau privada, cap ordre real. Totes les operacions són simulades.

## Instal·lació

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -e ".[dev]"
copy config\config.example.yaml config\config.yaml
```

## Ordres (fita 1)

| Ordre | Què fa |
|---|---|
| `investbot check-config` | Valida el YAML i mostra la configuració efectiva |
| `investbot strategies` | Llista les estratègies registrades i els seus paràmetres |
| `investbot pairs` | Metadades de Kraken dels parells (ordre mínima, precisió); les desa per treballar sense xarxa |
| `investbot fetch-recent` | Descarrega les últimes 720 espelmes tancades (OHLC) |
| `investbot backfill-trades` | Reconstrueix l'històric a partir dels trades públics. Lent però reprenible |
| `investbot import-csv FITXER --pair BTC/EUR` | Importa un fitxer OHLCVT de Kraken |
| `investbot data-status --gaps` | Cobertura de dades i forats |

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

## Afegir una estratègia

1. Crea `src/investbot/strategy/la_meva.py`.
2. Defineix una subclasse de `Strategy` amb `name`, `Params` i `on_candle()`, i decora-la amb `@register`.
3. Posa `strategy.name: la_meva` al YAML.

No cal tocar res més: el registre la descobreix sola, el YAML en valida els paràmetres,
i el nom de l'estratègia quedarà registrat a cada operació.

## Full de ruta

1. ✅ Esquelet, configuració, client públic de Kraken, històric
2. ✅ Cartera, comissions i broker simulat
3. Gestor de risc (mida per operació, stop-loss, límit diari, drawdown màxim amb kill switch)
4. Motor de backtest + informe (vs. buy & hold)
5. Paper trading en viu + registre persistent (SQLite) + avisos per Telegram
6. Docker + desplegament al VPS (Ubuntu 24.04)
7. Tauler web (Streamlit) amb contrasenya
