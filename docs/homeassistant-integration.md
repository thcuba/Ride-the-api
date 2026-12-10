# L'integrazione di Home Assistant

Vive **in questo repository**, in `custom_components/ride_the_api/`: un solo progetto da mantenere e un
solo posto da cui installarla. Non è un secondo prodotto — è il consumatore più comodo del
[catalogo](connectors.md).

```
   ride-the-api (il catalogo)  ──►  /api/ha/devices  ──►  integrazione HA  ──►  entità, aree, servizi
              ▲                                            ▲
              │                                            │
        connettori / cloud emulato              config flow: URL + chiave
```

## Cosa aggiunge rispetto a MQTT discovery

MQTT funziona già e resta la strada a costo zero. L'integrazione serve per l'esperienza:

- **config flow**: indirizzo e chiave da interfaccia, verificati prima di salvare. Nessun YAML.
- **device registry**: il dispositivo è un dispositivo vero, con area, nome modificabile e
  `configuration_url` che porta all'API.
- **entità tipizzate**, non payload: `vacuum.start`, `vacuum.pause`, `vacuum.return_to_base` come
  azioni, e la batteria come sensore con la sua classe.
- **availability e riconnessione** gestite da Home Assistant.
- **distribuzione**: HACS installa da qui, senza clonare niente.

## Installazione

### Con HACS

1. HACS → Integrazioni → menu → **Repository personalizzati**.
2. Aggiungi `https://github.com/thcuba/Ride-the-api`, categoria **Integration**.
3. Installa "Ride the API" e riavvia Home Assistant.

HACS installa l'ultima **release**: serve un tag (il versioning lo decide Ivano).

### A mano

```sh
cp -r custom_components/ride_the_api /config/custom_components/
# poi riavvia Home Assistant
```

## Configurazione

Impostazioni → Dispositivi e servizi → **Aggiungi integrazione** → "Ride the API".

| Campo | Cosa mettere |
|---|---|
| Indirizzo dell'API | `http://192.168.178.200:8911` (dove gira ride-the-api) |
| Chiave API | la tua `security.password`, inviata come header `X-API-Key` |

La chiave viene provata subito: se l'API non risponde o la rifiuta, la configurazione non viene
salvata. La chiave resta nell'entry di Home Assistant e non viene mai scritta nei log.

## Cosa crea

Guidato dalle **capability** che il catalogo dichiara, non dal brand:

| Capability nel catalogo | Entità creata |
|---|---|
| `cleaning_control` | `vacuum` con start / stop / pause / return to base |
| `fan_speed_control` | velocità ventola, sul `vacuum` o sul `climate` |
| `battery_monitoring` | `sensor` batteria (classe batteria, %) |
| `mode_control` / `temperature_control` | `climate` con modi, temperatura target e corrente |
| `indoor_temp_sensor` | temperatura corrente del `climate` |

Il `climate` è il pezzo che serve ai condizionatori: senza, un connettore che dichiara
`mode_control` (Midea in LAN, o qualunque cosa arrivi da Home Assistant) non avrebbe entità
corrispondenti. La temperatura viene tenuta tra 16 e 30 °C: fuori da lì non è una regolazione. I modi
dichiarati da un connettore vincono sull'assunzione di default — non tutti sanno fare il caldo.

Un connettore aggiunto domani che dichiara `cleaning_control` compare qui senza toccare il codice
dell'integrazione. Questo è il motivo per cui il catalogo è stato fatto prima.

Uno stato che l'integrazione non conosce **non viene inventato**: l'entità resta senza attività
invece di dire "in pausa" quando non lo è.

## Cosa non fa

- **non sostituisce i connettori**: se un dispositivo non è nel catalogo, non compare qui;
- **non risolve il vocabolario**: l'integrazione consuma ciò che il catalogo sa, non lo scopre;
- **non richiede Home Assistant a ride-the-api**: la dipendenza va in una direzione sola, e l'API
  resta usabile da uno script o da un altro consumatore.

## Cosa è stato verificato, e cosa no

Verificato, senza Home Assistant:

- la traduzione del vocabolario (`mapping.py`) e il rifiuto degli stati sconosciuti;
- la struttura del pacchetto e il manifest che Home Assistant richiede;
- la copertura delle traduzioni `it`/`en` rispetto a `strings.json`;
- i comandi inviati sono quelli che gli handler del catalogo già capiscono (`start`, `pause`,
  `stop`, `return_to_base`, `set_mode`, `set_target_temperature`, `set_fan_speed`, `power_on`,
  `power_off`);
- la struttura del componente secondo il validatore ufficiale di Home Assistant (**hassfest**, in CI).

**Non verificato:** il caricamento dentro un'istanza reale di Home Assistant. Le parti che dipendono
da HA (`coordinator`, `entity`, piattaforme) non sono state eseguite in HA. Va provato installando il
componente e guardando i log: è il passo che manca, e va detto invece di dedurlo dai test.
