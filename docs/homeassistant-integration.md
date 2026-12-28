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

Il **hub** decide che cosa è un dispositivo, non l'integrazione. `core/entity_model.py` legge le
capability che il catalogo dichiara e produce una lista di *descrittori*: piattaforma, nome,
`device_class`, unità, stato corrente e la mappa dei comandi. L'integrazione non fa che renderli.

| Capability nel catalogo | Entità creata |
|---|---|
| `temperature_control` / `mode_control` / `humidity_control` / `zone_control` | `climate` con modi, temperatura target e corrente, umidità |
| `fan_speed_control` / `swing_control` | velocità ventola e oscillazione, sul `climate` |
| `vacuum` / `mop` / `dock_control` | `vacuum` con start / stop / pause / return to base |
| `cover_control` | `cover` con posizione |
| `light_control` | `light` con luminosità |
| `media_control` | `media_player` |
| `lock_control` | `lock` |
| `camera` | `camera` |
| `self_clean` | `button` |
| `heat_recovery` / `scheduling` | `switch` |
| `battery` / `power_monitoring` / `energy_reporting` | `sensor` con la classe e l'unità giuste |
| `cycle_history` | `event` con `event_types: ["cycle_done"]`, più lo storico su `/api/ha/devices/{id}/cycles` |
| `indoor_temp_sensor` / `outdoor_temp_sensor` / `humidity_sensor` / `air_quality_sensor` | `sensor` in sola lettura |
| `position` | `sensor` percentuale |
| *(nessuna)* | `sensor` con gli attributi grezzi, così il dispositivo resta almeno visibile |

Il `climate` è il pezzo che serve ai condizionatori: senza, un connettore che dichiara
`mode_control` (Midea in LAN, o qualunque cosa arrivi da Home Assistant) non avrebbe entità
corrispondenti. La temperatura viene tenuta tra 16 e 30 °C: fuori da lì non è una regolazione. I modi
dichiarati da un connettore vincono sull'assunzione di default — non tutti sanno fare il caldo.

Un connettore aggiunto domani che dichiara una capability nuova compare qui senza toccare il codice
dell'integrazione. Questo è il motivo per cui il catalogo è stato fatto prima.

Uno stato che l'integrazione non conosce **non viene inventato**: l'entità resta senza attività
invece di dire "in pausa" quando non lo è.

### Il vocabolario dello stato

Il catalogo tiene lo stato di un dispositivo in un dizionario piatto, e queste sono le chiavi che
un connettore deve scrivere. Sono anche quelle che `/api/ha/devices` serve e che ogni consumatore
(integrazione, MQTT discovery, REST) legge: un connettore che inventa un nome diverso non rompe
niente in modo visibile, produce solo entità mute.

| Chiave | Significato | Chi la scrive |
|---|---|---|
| `power` | acceso/spento | Midea, Shelly, qualunque connettore con `power` |
| `temp_target` | temperatura impostata | Midea (`target_temperature` → `temp_target`) |
| `temp_current` | temperatura misurata | Midea (`indoor_temperature` → `temp_current`) |
| `temp_outdoor` | temperatura esterna | Midea |
| `humidity` | umidità relativa | Midea |
| `power_watts` | potenza assorbita | Midea (`realtime_power`) |
| `energy` | energia cumulata | connettori con `energy_reporting` |
| `mode` | modo HVAC (`auto`, `cool`, `dry`, `heat`, `fan_only`) | Midea |
| `fan_speed` | velocità ventola (`auto`, `silent`, `low`, `medium`, `high`) | Midea |
| `swing_mode` | oscillazione | Midea |
| `battery` | batteria in percentuale | bridge JSON-over-MQTT |
| `status` | stato di un robot (`idle`, `cleaning`, `docked`, …) | bridge JSON-over-MQTT |
| `position` | posizione di una tapparella, 0-100 | connettori con `cover_control` |
| `brightness` | luminosità, 0-255 | connettori con `light_control` |
| `speed` | velocità di un ventilatore, percentuale | connettori con `fan_speed_control` |
| `air_quality` | indice di qualità dell'aria | connettori con `air_quality_sensor` |

La lista vive in `core/entity_model.py` come `CANONICAL_STATE_KEYS`, e un test la confronta con
quello che i connettori scrivono davvero. Un adapter che parla `DeviceState` usa invece i campi
della dataclass (`temp_actual`, `on_off`): il modello legge entrambi, ma il catalogo scrive queste.

### Il servizio `send_command`

Una capability che il hub sa descrivere ma per cui non esiste ancora una piattaforma (per ora
`media_player`, `lock`, `camera`) non resta muta: il servizio `ride_the_api.send_command` accetta
`device_id`, `command` e `params` e li inoltra a `POST /api/ha/devices/{id}/command`. È la stessa
strada che usano le entità, quindi non c'è un secondo percorso da tenere allineato.

### I cicli di lavoro

Un robot che finisce di pulire è un evento, non un cambio di stato: lo stato torna a `idle` e
l'informazione — quanto è durato, con che programma, quanta energia — va persa se nessuno la scrive.
Un dispositivo che dichiara `cycle_history` la scrive.

L'entità è un `event` con un solo tipo, `cycle_done`. In Home Assistant un `event` è la piattaforma
giusta per "è successo qualcosa": non ha uno stato da interpretare, ha un momento, e le automazioni
si agganciano a quello. Il payload MQTT porta `event_types` in cima, dove Home Assistant lo cerca.

Lo storico è in `core/cycle_history.py`, su file, con un tetto di record (`DEFAULT_MAX_RECORDS`) e
una scrittura atomica. Un file corrotto non viene sovrascritto: lo store si dichiara `degraded` e
smette di scrivere, perché distruggere una storia illeggibile è peggio che non aggiungerne.

```sh
# gli ultimi eventi emessi dal catalogo
curl -s -H "X-API-Key: $RIDE_API_KEY" http://ride-the-api.local:8911/api/ha/events

# i cicli di un dispositivo
curl -s -H "X-API-Key: $RIDE_API_KEY" http://ride-the-api.local:8911/api/ha/devices/robot-cucina/cycles
```

Che cosa sia un ciclo lo decide il profilo del dispositivo, non il connettore: vedi
[device profiles](device-profiles.md).

### Le ore tranquille, e il freno

Due dispositivi in due stanze diverse hanno lo stesso problema: il robot che parte alle 6:30, il
condizionatore che riparte dopo un blackout. Il gate in `core/safety.py` risolve entrambi con due
campi, e vale per qualunque connettore, non solo per questo.

```yaml
connectors:
  homeassistant:
    quiet_hours: "23:00-07:00"   # niente comandi in questa finestra
    inhibit_topic: ride/inhibit  # un topic MQTT che vale "1" ferma tutto
```

La finestra attraversa la mezzanotte senza casi speciali (`parse_window` / `in_window`). Un comando
**esente** passa comunque: stop, pausa, spegnimento, dock. Un meccanismo di sicurezza che impedisce
di fermare un robot non è un meccanismo di sicurezza, è un guasto. La lista di base è
`DEFAULT_EXEMPT`, e un profilo può aggiungerne.

Un comando bloccato non sparisce: `POST /api/ha/devices/{id}/command` accetta `defer_until` (ISO
8601) e il comando viene eseguito quando la finestra si chiude, invece di essere rifiutato e
dimenticato.

### Il preflight

Prima di dichiarare che qualcosa non funziona, vale la pena chiedersi se è configurato. `GET
/api/ha/preflight` risponde a quella domanda in un colpo solo: catalogo, connettori, broker MQTT,
API cloud, certificati, gate, profili.

```sh
curl -s -H "X-API-Key: $RIDE_API_KEY" http://ride-the-api.local:8911/api/ha/preflight
curl -s -H "X-API-Key: $RIDE_API_KEY" "http://ride-the-api.local:8911/api/ha/preflight?only=certs"
```

Ogni controllo ha un esito esplicito — `pass`, `warn`, `fail`, `skip` — e uno `skip` è
un'informazione, non un silenzio: "non ho potuto verificarlo" e "va bene" sono cose diverse e
restano distinte. I certificati in scadenza entro 30 giorni sono un `warn`, non un `fail`, perché
un certificato che scade domani funziona oggi.

Lo stesso codice gira come comando, per chi vuole guardare prima di avviare:

```sh
python -m core.preflight
python -m core.preflight --only certs --only mqtt
```

L'add-on lo esegue all'avvio e scrive l'esito nel log, senza bloccare: un preflight che impedisce
l'avvio sarebbe un secondo modo di rompere l'installazione.

## Le tre strade per arrivare in Home Assistant

| Strada | Quando serve | Dove |
|---|---|---|
| **MQTT discovery** | hai già un broker e vuoi zero componenti da installare | `core/mqtt_discovery.py`, `GET /api/ha/mqtt/discovery` (anteprima), `POST /api/ha/mqtt/discovery/publish` |
| **Integrazione HACS** | vuoi config flow, device registry, aree e servizi | `custom_components/ride_the_api/` |
| **Add-on HAOS** | vuoi che il hub giri *dentro* Home Assistant OS | `deploy/haos/` |

Le tre leggono lo stesso `core/entity_model.py`: non possono divergere su che cosa è un dispositivo.

`GET /api/ha/mqtt/discovery` restituisce i payload senza pubblicare niente — serve a chi ha già un
broker ma vuole vedere che cosa il hub direbbe, o a chi pubblica con i propri strumenti.
`POST /api/ha/mqtt/discovery/publish` pubblica sul broker configurato nella sezione `homeassistant`
della configurazione, e risponde `409` se quel broker non c'è invece di inventare un indirizzo.
`POST /api/ha/profiles/{id}/onboard` fa la stessa cosa per il solo dispositivo descritto da un
profilo, partendo dal profilo stesso: catalogo, entità e discovery nascono dai dati del profilo,
e `?publish=true` li manda al broker (le altre chiamate restano in locale, senza rete).

La discovery MQTT è **di sola lettura**: il payload contiene solo chiavi che Home Assistant
riconosce (`unique_id`, `name`, `device`, `device_class`, `unit_of_measurement`,
`json_attributes_topic`) e nessun `command_topic`, perché nessun processo del hub ascolta un topic
di comando. Un `command_topic` verso un topic muto darebbe entità che sembrano comandabili e non lo
sono. Per comandare i dispositivi ci sono due strade, entrambe reali: l'integrazione HACS, oppure
`POST /api/ha/devices/{id}/command`.

## Cosa non fa

- **non sostituisce i connettori**: se un dispositivo non è nel catalogo, non compare qui;
- **non risolve il vocabolario**: l'integrazione consuma ciò che il catalogo sa, non lo scopre;
- **non richiede Home Assistant a ride-the-api**: la dipendenza va in una direzione sola, e l'API
  resta usabile da uno script o da un altro consumatore.

## Cosa è stato verificato, e cosa no

Verificato, senza Home Assistant:

- la costruzione dei descrittori da `DeviceInfo` + `DeviceState` e dal dizionario piatto del catalogo
  (`tests/test_entity_model.py`);
- la traduzione del vocabolario (`mapping.py`) e il rifiuto degli stati sconosciuti;
- la struttura del pacchetto e il manifest che Home Assistant richiede;
- che ogni piattaforma nominata in `__init__.py` esista come file e sia una che `entity_model` sa
  produrre (`tests/test_homeassistant_integration.py`);
- la copertura delle traduzioni `it`/`en` rispetto a `strings.json`;
- i comandi inviati sono quelli che gli handler del catalogo già capiscono (`start`, `pause`,
  `stop`, `return_to_base`, `set_mode`, `set_target_temperature`, `set_temperature`, `set_fan_speed`,
  `set_swing`, `power_on`, `power_off`, `turn_on`, `turn_off`);
- che il vocabolario dello stato del catalogo (`temp_current`, `power`, `status`, …) arriva fino
  alle entità, e che i nomi vecchi restano letti come fallback (`tests/test_entity_model.py`,
  `tests/test_homeassistant_integration.py`);
- che i payload di discovery MQTT contengono solo chiavi che Home Assistant riconosce
  (`tests/test_device_catalog.py`);
- le rotte `/api/ha/devices`, `/api/ha/devices/{id}/entities`, `/api/ha/capabilities` e le due rotte
  di discovery MQTT (`tests/test_device_catalog.py`);
- le rotte nuove: `/api/ha/events`, `/api/ha/devices/{id}/cycles`, `/api/ha/profiles`,
  `/api/ha/profiles/{id}`, `/api/ha/profiles/validate`, `/api/ha/preflight`
  (`tests/test_device_profile.py`, `tests/test_preflight.py`);
- il percorso generico di onboarding (`POST /api/ha/profiles/{id}/onboard`): dal profilo al
  dispositivo nel catalogo, alle entità e ai payload di discovery, con un secondo produttore
  aggiunto come solo dato e senza toccare il codice (`tests/test_onboarding.py`);
- il gate delle ore tranquille e dell'inibizione, compresi gli esenti e la finestra che attraversa
  la mezzanotte (`tests/test_safety.py`, `tests/test_connectors.py`);
- lo storico dei cicli, compreso il rifiuto di sovrascrivere un file corrotto
  (`tests/test_device_profile.py`);
- il preflight, gruppo per gruppo, compresi i certificati in scadenza e i controlli dichiarati dai
  profili (`tests/test_preflight.py`);
- la struttura del componente secondo il validatore ufficiale di Home Assistant (**hassfest**, in CI);
- il `repository.yaml` nella radice del repo, `deploy/haos/icon.png` accanto a `config.yaml` e
  `custom_components/ride_the_api/brand/icon.png` per l'icona locale dell'integrazione
  (`tests/test_homeassistant_integration.py`).

**Non verificato:** il caricamento dentro un'istanza reale di Home Assistant. Le parti che dipendono
da HA (`coordinator`, `entity`, piattaforme) non sono state eseguite in HA. Va provato installando il
componente e guardando i log: è il passo che manca, e va detto invece di dedurlo dai test.
