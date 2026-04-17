# Alexa Plex Music Skill

Steuere deine persönliche Plex-Musikbibliothek per Sprachbefehl über Amazon Alexa.
Jeder Nutzer verbindet seinen eigenen Plex-Account über den Account-Linking-Mechanismus
von Alexa — es wird kein gemeinsames Konto benötigt.

## Sprachbefehle

| Befehl | Beispiel |
|---|---|
| Song abspielen | „Alexa, sag Plex Musik, spiele Bohemian Rhapsody" |
| Song von Künstler | „Alexa, sag Plex Musik, spiele Hotel California von Eagles" |
| Künstler | „Alexa, sag Plex Musik, spiele Musik von Queen" |
| Album | „Alexa, sag Plex Musik, spiele das Album Thriller" |
| Playlist | „Alexa, sag Plex Musik, spiele die Playlist Chill Vibes" |
| Pause | „Alexa, pause" |
| Weiter | „Alexa, weiter" |
| Nächster Titel | „Alexa, nächster" |
| Vorheriger Titel | „Alexa, zurück" |
| Stop | „Alexa, stop" |
| Hilfe | „Alexa, Hilfe" |

## Architektur

```
Nutzer (Alexa-Gerät)
        │
        ▼
  Alexa Skill Lambda          ←── Account-Token (Plex X-Plex-Token)
  (lambda/skill_handler.py)
        │
        ├── Plex API Client (lambda/plex_client.py)
        │         │
        │         └── plex.tv + Plex Media Server
        │
        └── DynamoDB (plex-skill-state)
              └── Wiedergabeliste pro Nutzer

OAuth-Bridge Lambda                ◄── Alexa Account Linking Flow
(oauth_bridge/handler.py)
        │
        └── DynamoDB (plex-oauth-state)
              └── PIN- und Code-Zustand (TTL 5–10 min)
```

### Komponenten

| Verzeichnis | Inhalt |
|---|---|
| `lambda/` | Alexa-Skill-Handler + Plex-API-Client |
| `oauth_bridge/` | OAuth-2.0-Bridge für Plex-PIN-Auth |
| `interaction_model/` | Alexa Interaction Models (de-DE, en-US) |
| `infrastructure/` | AWS SAM CloudFormation Template |

## Voraussetzungen

- **AWS-Konto** mit Rechten für Lambda, DynamoDB, API Gateway, IAM
- **[AWS SAM CLI](https://docs.aws.amazon.com/serverless-application-model/latest/developerguide/install-sam-cli.html)** installiert
- **[Alexa Developer Console](https://developer.amazon.com/alexa/console/ask)** Account
- **Plex Media Server** (erreichbar über Plex Relay oder öffentliche IP)

## Deployment

### 1. Plex Client ID generieren

```bash
python3 -c "import uuid; print(uuid.uuid4())"
# Beispiel: 7f3a1b2c-4d5e-6f7g-8h9i-0j1k2l3m4n5o
```

Notiere die UUID — sie wird in Schritt 3 benötigt.

### 2. AWS SAM bauen und deployen

```bash
cd infrastructure

sam build \
  --template template.yaml \
  --use-container

sam deploy \
  --guided \
  --stack-name plex-music-skill \
  --parameter-overrides PlexClientId=<DEINE_UUID>
```

`sam deploy --guided` fragt nach Region, S3-Bucket etc. Die Outputs zeigen dir:
- **SkillFunctionArn** — ARN der Skill-Lambda
- **OAuthAuthorizeUrl** — Authorization URI für Account Linking
- **OAuthTokenUrl** — Access Token URI für Account Linking

### 3. Alexa Skill anlegen

1. Öffne die [Alexa Developer Console](https://developer.amazon.com/alexa/console/ask).
2. **Neuen Skill erstellen** → Typ: *Custom* → Hosting: *Provision your own*.
3. **Endpoint** → *AWS Lambda ARN* → Füge den `SkillFunctionArn` aus Schritt 2 ein.
4. **Interaction Model** → JSON Editor → Inhalt von `interaction_model/de-DE.json` einfügen → Save & Build.
5. **Account Linking** aktivieren:
   - Auth Code Grant
   - Authorization URI: `OAuthAuthorizeUrl` (aus SAM-Output)
   - Access Token URI: `OAuthTokenUrl` (aus SAM-Output)
   - Client ID: `<DEINE_UUID>` (identisch mit `PlexClientId`)
   - Client Secret: beliebiger langer Zufallsstring (wird vom Bridge nicht geprüft, muss aber gesetzt sein)
   - Scope: *(leer lassen)*
6. **Skill ID** aus der Konsole kopieren und als `AlexaSkillId`-Parameter beim nächsten `sam deploy` angeben (empfohlen für Sicherheit).
7. Skill **Speichern & Testen**.

### 4. Account Linking (pro Nutzer)

Jeder Nutzer muss einmalig seinen Plex-Account verbinden:

1. Alexa-App öffnen → *Skills & Spiele* → Dein Skill → **Account verknüpfen**.
2. Browser öffnet sich → Plex-Login → Autorisieren.
3. Done — Alexa kennt ab jetzt den persönlichen Plex-Token.

## Lokale Entwicklung

```bash
# Abhängigkeiten installieren
cd lambda && pip install -r requirements.txt

# Unit-Tests (optional)
pytest tests/

# Lokal simulieren mit sam local
cd infrastructure
sam local invoke SkillFunction --event tests/events/play_song.json
```

## Bekannte Einschränkungen

- **Plex-Server muss aus dem Internet erreichbar sein** (über Plex Relay wird das automatisch
  sichergestellt, solange der Server Plex-Cloud-Dienst nutzt).
- **Direkte Audio-Streams** werden von Alexa nur für öffentlich erreichbare HTTPS-URLs
  unterstützt. Das Plex-Relay (`https://relay.plex.tv/...`) erfüllt diese Anforderung.
- **Warteschlange** ist auf 50 Titel begrenzt (konfigurierbar über `MAX_QUEUE` in
  `lambda/skill_handler.py`).
- **Formatunterstützung**: Alexa unterstützt MP3 und AAC. Plex transkodiert bei Bedarf,
  wenn der Stream-Endpunkt mit `.mp3`-Extension aufgerufen wird.

## Sicherheit

- Plex-Tokens werden ausschließlich in DynamoDB (verschlüsselt at rest) und im
  Alexa-Account-Linking-System gespeichert.
- OAuth-Bridge-Codes haben eine TTL von 10 Minuten.
- Jeder Nutzer kann seinen Plex-Account jederzeit in der Alexa-App trennen.
