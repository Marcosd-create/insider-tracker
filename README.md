# Insider-Tracker

Dieses Projekt prüft alle 15 Minuten die SEC nach neuen **Form-4-Meldungen**. Das sind die Pflichtmeldungen von US-Insidern wie CEOs, CFOs und Vorständen sowie von Großaktionären mit über 10 %. Insider müssen jeden Trade **innerhalb von 2 Werktagen** melden.

So funktioniert es:

- Das Programm filtert die **Käufe am offenen Markt** heraus und speichert sie.
- Die Käufe werden auf einer Webseite angezeigt.
- Bei größeren Käufen oder bei Investoren, die du beobachtest (⭐, z. B. Berkshire/Buffett), bekommst du eine **E-Mail** und/oder eine **Push-Nachricht** aufs Handy.

Außerdem führt `scripts/depot_engine.py` ein **automatisches 50.000-€-Test-Depot** nach der Insider-Strategie. Die Regeln stehen in `config.json` im Abschnitt `depot`, Details in der `ANLEITUNG.md` des Gesamtpakets.

Es läuft komplett kostenlos auf GitHub. Du brauchst keinen eigenen Server.

---

## Was öffentlich ist und was privat bleibt

| | Sichtbar für andere? |
|---|---|
| Code, `config.json`, gespeicherte Trades (öffentliche SEC-Daten) | ja, das Repository ist öffentlich |
| Deine E-Mail-Adresse, dein Passwort, dein ntfy-Kanal | **nein**, sie liegen als verschlüsselte GitHub-Secrets |
| Deine Handynummer | wird gar nicht gebraucht |

Die SEC verlangt bei jeder Anfrage einen Namen und eine Kontakt-E-Mail im `SEC_USER_AGENT`. Diese Angabe sieht nur die SEC, sie wird nicht veröffentlicht. Du kannst dafür auch eine Zweitadresse verwenden.

---

## Einrichtung (ca. 20 Minuten, am besten am PC)

### 1. Repository anlegen
1. Leg auf [github.com](https://github.com) ein Konto an, falls du noch keins hast.
2. Klick oben rechts auf **+**, dann auf **New repository**.
   - Name: `insider-tracker`
   - **Public** auswählen. Nur dann ist die Webseite kostenlos.
   - Klick auf **Create repository**.

### 2. Dateien hochladen
1. Entpacke die ZIP-Datei.
2. Klick im Repository auf **Add file**, dann **Upload files**. Zieh den **Inhalt** des Ordners `insider-tracker` hinein, also `scripts`, `docs`, `data`, `config.json` und `README.md`.
3. Klick auf **Commit changes**.
4. **Lege die Workflow-Datei von Hand an.** Ordner mit Punkt am Anfang (`.github`) werden beim Hochladen oft übersprungen.
   - Klick auf **Add file**, dann **Create new file**.
   - Als Dateiname gibst du genau `.github/workflows/insider.yml` ein.
   - Kopier den Inhalt der Datei `.github/workflows/insider.yml` aus der ZIP hinein.
   - Klick auf **Commit changes**.

### 3. E-Mail vorbereiten (Gmail)
1. Aktiviere die Bestätigung in zwei Schritten für dein Google-Konto, falls sie noch nicht an ist.
2. Öffne <https://myaccount.google.com/apppasswords> und erstelle ein App-Passwort, z. B. mit dem Namen „Insider-Tracker“.
3. Notier dir das 16-stellige Passwort. Es ist **nicht** dein normales Gmail-Passwort.

### 4. Push-Nachrichten vorbereiten (ntfy, optional)
1. Installier die App **ntfy** (Android/iOS).
2. Tipp auf **+** und abonniere ein Thema mit einem **langen, zufälligen Namen**, z. B. `born-insider-7kq2x9fz4m`.
   Wer den Namen kennt, kann mitlesen. Deshalb sollte er nicht zu erraten sein.

### 5. Secrets eintragen
Klick im Repository auf **Settings**, dann **Secrets and variables** und **Actions**. Unter **New repository secret** legst du an:

| Name | Inhalt | Pflicht? |
|---|---|---|
| `SEC_USER_AGENT` | z. B. `Born Insider-Tracker deine@mail.de` | **ja** |
| `SMTP_USER` | deine Gmail-Adresse | für E-Mail |
| `SMTP_PASS` | das App-Passwort aus Schritt 3 | für E-Mail |
| `MAIL_TO` | Empfänger, falls nicht die Gmail-Adresse selbst | nein |
| `NTFY_TOPIC` | dein Themenname aus Schritt 4 | für Push |
| `TWELVEDATA_API_KEY` | dein Schlüssel von twelvedata.com | für das Test-Depot |

### 6. Webseite einschalten
1. Klick auf **Settings**, dann **Pages**.
   - Unter **Source** wählst du **Deploy from a branch**.
   - Unter **Branch** wählst du `main` und den Ordner `/docs`, dann **Save**.
2. Nach 1–2 Minuten ist die Seite erreichbar unter `https://DEINNAME.github.io/insider-tracker/`.
3. Optional kannst du die Adresse in die Benachrichtigungen einbauen. Dazu gehst du auf **Settings**, **Secrets and variables**, **Actions**, öffnest den Tab **Variables** und legst mit **New repository variable** `SITE_URL` mit dieser Adresse an.

### 7. Starten und testen
1. Öffne den Tab **Actions**. Falls GitHub fragt, aktivierst du die Workflows.
2. Klick links auf **Insider-Tracker**, dann auf **Run workflow**.
3. Öffne den Lauf und prüf das Log. Dort sollte zum Beispiel „12 neue Form-4-Meldungen gefunden“ stehen.

Danach läuft alles automatisch alle 15 Minuten.

---

## Einstellungen (`config.json`)

| Einstellung | Bedeutung | Standard |
|---|---|---|
| `min_value_usd` | Ab diesem Betrag wird ein Kauf auf der Webseite gespeichert | 100.000 $ |
| `notify_min_value_usd` | Ab diesem Betrag kommt eine Benachrichtigung | 250.000 $ |
| `include_sales` | Auch Verkäufe speichern (`true`/`false`). Verkäufe von ⭐-Investoren werden immer gespeichert. | `false` |
| `skip_10b5_1_plans` | Vorab geplante Trades (10b5-1-Pläne) ignorieren | `false` |
| `watch_owners` | Namen, die immer gemeldet werden, egal wie hoch der Betrag ist. SEC-Schreibweise: Nachname zuerst, z. B. `"BUFFETT WARREN"` | Berkshire, Buffett, Icahn, Ackman/Pershing |
| `watch_tickers` | Aktien, bei denen du jeden Insider-Kauf sehen willst, z. B. `["NVDA", "PLTR"]` | leer |
| `max_trades_stored` | So viele Trades bleiben auf der Webseite | 1000 |

Zum Ändern öffnest du `config.json` auf GitHub, klickst auf den Stift ✏️ und dann auf **Commit changes**.

---

## Grenzen, die du kennen solltest

- **Die Verzögerung bleibt.** Insider haben bis zu 2 Werktage Zeit für ihre Meldung. Du erfährst also schnell von der *Meldung*, aber der Trade selbst war schon vorher.
- **GitHub-Zeitpläne** verspäten sich manchmal um 5–30 Minuten.
- **Buffett/Berkshire** taucht nur bei Firmen auf, an denen Berkshire mehr als 10 % hält. Alle anderen Käufe erscheinen erst im quartalsweisen 13F.
- **10b5-1-Pläne** sind Trades, die Monate vorher festgelegt wurden. Sie sagen deshalb wenig über die aktuelle Einschätzung des Insiders aus.
- Wenn ein Lauf fehlschlägt, schickt GitHub dir automatisch eine E-Mail an deine GitHub-Adresse.

## Probleme?

- **„SEC_USER_AGENT fehlt“**: Das Secret aus Schritt 5 fehlt oder hat einen Tippfehler.
- **Fehler beim Speichern („permission denied“ / 403 beim push)**: Geh auf **Settings**, **Actions**, **General**, **Workflow permissions** und stell **Read and write permissions** ein.
- **Keine E-Mail**: Prüf das App-Passwort. Es muss ohne Leerzeichen eingetragen sein.
- **Die Webseite zeigt nichts**: Warte den ersten erfolgreichen Lauf ab. Danach Seite neu laden.

---

*Keine Anlageberatung. Datenquelle: SEC EDGAR (öffentliche Pflichtmeldungen).*
